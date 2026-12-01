//! Glowbo tray: a tray icon that glows the colour of your lights, a quick-actions menu,
//! and a native window (WebView2) around the Glowbo web UI. It also supervises the
//! Python light engine: starts it, restarts it if it crashes, and quits with it.
//!
//! `Glowbo.exe` opens the window; `Glowbo.exe --hidden` (Start with Windows) stays in the tray.

#![windows_subsystem = "windows"]

mod api;
mod icon;

use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command};
use std::sync::{mpsc, Arc};
use std::thread;
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tao::dpi::{LogicalSize, PhysicalPosition, PhysicalSize};
use tao::event::{Event, StartCause, WindowEvent};
use tao::event_loop::{ControlFlow, EventLoopBuilder, EventLoopProxy, EventLoopWindowTarget};
use tao::window::{Theme, Window, WindowBuilder};
use tray_icon::menu::{CheckMenuItem, Menu, MenuEvent, MenuItem, PredefinedMenuItem, Submenu};
use tray_icon::{MouseButton, MouseButtonState, TrayIcon, TrayIconBuilder, TrayIconEvent};
use wry::{WebContext, WebView, WebViewBuilder};

/// Single-instance lock; a second Glowbo.exe sends SHOW_MAGIC to it to bring the window up.
/// The magic means a web page (which can only send HTTP) can't pop the window.
const SHOW_ADDR: &str = "127.0.0.1:8138";
const SHOW_MAGIC: &[u8; 12] = b"glowbo-show\n";
const CREATE_NO_WINDOW: u32 = 0x0800_0000;
const BG: (u8, u8, u8, u8) = (8, 8, 12, 255);
const TRAY_PX: u32 = 32;
/// The packaged engine (PyInstaller build), at <root>/engine/ next to Glowbo.exe.
const ENGINE_EXE: &str = "glowbo-engine.exe";

/// The CSS width the desktop layout is designed around. The page zoom follows the
/// window: a wider window scales the whole UI up, like a native app would.
const DESIGN_WIDTH: f64 = 1280.0;

/// Windows' Accessibility > Text size (100-225 %). WebView2 multiplies every page by it,
/// on top of the monitor scale, which is what made the window show the phone layout.
fn text_scale() -> f64 {
    use windows_sys::Win32::System::Registry::{RegGetValueW, HKEY_CURRENT_USER, RRF_RT_REG_DWORD};
    let wide = |s: &str| s.encode_utf16().chain(Some(0)).collect::<Vec<u16>>();
    let (key, name) = (wide("Software\\Microsoft\\Accessibility"), wide("TextScaleFactor"));
    let mut value: u32 = 0;
    let mut size = std::mem::size_of::<u32>() as u32;
    // SAFETY: valid null-terminated UTF-16 strings and a correctly sized out-buffer.
    let rc = unsafe {
        RegGetValueW(HKEY_CURRENT_USER, key.as_ptr(), name.as_ptr(), RRF_RT_REG_DWORD, std::ptr::null_mut(),
                     (&mut value as *mut u32).cast(), &mut size)
    };
    if rc == 0 && (100..=500).contains(&value) { f64::from(value) / 100.0 } else { 1.0 }
}

/// Where the window was last left: "x y w h" in physical pixels.
fn geometry_file() -> Option<PathBuf> {
    std::env::var_os("LOCALAPPDATA").map(|d| PathBuf::from(d).join("Glowbo").join("window.txt"))
}

fn load_geometry() -> Option<(PhysicalPosition<i32>, PhysicalSize<u32>)> {
    let text = std::fs::read_to_string(geometry_file()?).ok()?;
    let v: Vec<i64> = text.split_whitespace().filter_map(|s| s.parse().ok()).collect();
    if v.len() != 4 || v[2] < 300 || v[3] < 300 {
        return None;
    }
    Some((PhysicalPosition::new(v[0] as i32, v[1] as i32), PhysicalSize::new(v[2] as u32, v[3] as u32)))
}

fn save_geometry(w: &Window) {
    if w.is_minimized() || w.is_maximized() {
        return;
    }
    if let (Some(path), Ok(pos)) = (geometry_file(), w.outer_position()) {
        let size = w.inner_size();
        let _ = std::fs::write(path, format!("{} {} {} {}", pos.x, pos.y, size.width, size.height));
    }
}

const LOADING_HTML: &str = r#"<!doctype html><html><body style="margin:0;height:100vh;display:grid;
place-items:center;background:#08080c;color:#8a8a9c;font:15px 'Segoe UI',sans-serif">
Starting Glowbo&hellip;</body></html>"#;

enum UserEvent {
    Tray(TrayIconEvent),
    Menu(MenuEvent),
    State(Option<Value>),
    Moods(Vec<(String, String, String)>),
    Show,
}

fn scenes() -> Vec<(&'static str, Vec<Value>)> {
    vec![
        ("Relax", vec![json!({"kelvin": 2700, "bri": 150})]),
        ("Focus", vec![json!({"kelvin": 4600, "bri": 254})]),
        ("Movie", vec![json!({"kelvin": 2200, "bri": 35})]),
        ("Night", vec![json!({"kelvin": 2000, "bri": 4})]),
        ("Gaming", vec![json!({"rgb": [130, 40, 255], "bri": 210}), json!({"rgb": [0, 190, 255], "bri": 210})]),
        ("Sunset", vec![json!({"rgb": [255, 100, 20], "bri": 190}), json!({"rgb": [255, 30, 110], "bri": 170})]),
        ("Ocean", vec![json!({"rgb": [0, 110, 255], "bri": 170}), json!({"rgb": [0, 220, 180], "bri": 150})]),
        ("Purple haze", vec![json!({"rgb": [150, 50, 255], "bri": 180})]),
    ]
}

// ------------------------------------------------------------------ engine process

struct Engine {
    root: Option<PathBuf>,
    child: Option<Child>,
    started: Instant,
    restarts: Vec<Instant>,
}

impl Engine {
    fn start(&mut self) -> Result<(), String> {
        let root = self.root.clone().ok_or("Can't find the Glowbo folder")?;
        // A release ships the engine as an exe; a source checkout runs it from its venv.
        let packaged = root.join("engine").join(ENGINE_EXE);
        let mut cmd = if packaged.exists() {
            let mut c = Command::new(packaged);
            c.arg("--no-browser");
            c
        } else {
            let py = root.join(".venv").join("Scripts").join("pythonw.exe");
            if !py.exists() {
                return Err("Not set up yet: run Glowbo.cmd once".into());
            }
            let mut c = Command::new(py);
            c.args(["-m", "glowbo", "--no-browser"]);
            c
        };
        let child = cmd
            .current_dir(&root)
            .creation_flags(CREATE_NO_WINDOW)
            .spawn()
            .map_err(|e| format!("Couldn't start the engine: {e}"))?;
        self.child = Some(child);
        self.started = Instant::now();
        Ok(())
    }

    /// The exit code, once, if the engine we started has exited.
    fn exited(&mut self) -> Option<i32> {
        let status = self.child.as_mut()?.try_wait().ok()??;
        self.child = None;
        Some(status.code().unwrap_or(-1))
    }

    fn wait(&mut self, timeout: Duration) {
        let until = Instant::now() + timeout;
        while self.child.is_some() && Instant::now() < until {
            if self.exited().is_some() {
                break;
            }
            thread::sleep(Duration::from_millis(100));
        }
    }
}

/// The install folder: the first parent of the exe holding the packaged engine or the source.
fn find_root() -> Option<PathBuf> {
    let exe = std::env::current_exe().ok()?;
    exe.ancestors()
        .skip(1)
        .take(6)
        .find(|d| d.join("engine").join(ENGINE_EXE).exists() || d.join("glowbo").join("__main__.py").exists())
        .map(Path::to_path_buf)
}

// ------------------------------------------------------------------ menu

struct Items {
    status: MenuItem,
    power: MenuItem,
    screen: CheckMenuItem,
    music: CheckMenuItem,
    moods: Submenu,
    moods_loaded: bool,
    release: MenuItem,
}

fn build_menu() -> (Menu, Items) {
    let menu = Menu::new();
    let status = MenuItem::with_id("status", "Starting…", false, None);
    let open = MenuItem::with_id("open", "Open Glowbo", true, None);
    let power = MenuItem::with_id("power", "Turn all off", false, None);
    let scenes_menu = Submenu::with_id("scenes", "Scenes", true);
    for (i, (name, _)) in scenes().iter().enumerate() {
        let _ = scenes_menu.append(&MenuItem::with_id(format!("scene:{i}"), *name, true, None));
    }
    let screen = CheckMenuItem::with_id("screen", "Screen sync", true, false, None);
    let music = CheckMenuItem::with_id("music", "Music sync", true, false, None);
    let moods = Submenu::with_id("moods", "Moods", true);
    let _ = moods.append_items(&[
        &MenuItem::with_id("mood_surprise", "Surprise me", true, None),
        &MenuItem::with_id("mood_stop", "Stop mood", true, None),
        &PredefinedMenuItem::separator(),
    ]);
    let release = MenuItem::with_id("release", "Release to phone", true, None);
    let quit = MenuItem::with_id("quit", "Quit Glowbo", true, None);
    let _ = menu.append_items(&[
        &status,
        &PredefinedMenuItem::separator(),
        &open,
        &power,
        &scenes_menu,
        &moods,
        &PredefinedMenuItem::separator(),
        &screen,
        &music,
        &PredefinedMenuItem::separator(),
        &release,
        &quit,
    ]);
    (menu, Items { status, power, screen, music, moods, moods_loaded: false, release })
}

/// One submenu per category, filled once the engine has told us its moods.
fn fill_moods(items: &mut Items, list: &[(String, String, String)]) {
    if items.moods_loaded {
        return;
    }
    let mut cats: Vec<(String, Submenu)> = Vec::new();
    for (cat, id, name) in list {
        if !cats.iter().any(|(c, _)| c == cat) {
            cats.push((cat.clone(), Submenu::new(cat, true)));
        }
        if let Some((_, sub)) = cats.iter().find(|(c, _)| c == cat) {
            let _ = sub.append(&MenuItem::with_id(format!("mood:{id}"), name, true, None));
        }
    }
    for (_, sub) in &cats {
        let _ = items.moods.append(sub);
    }
    items.moods_loaded = true;
}

// ------------------------------------------------------------------ app

struct App {
    tray: Option<TrayIcon>,
    items: Items,
    ui: Option<(Window, WebView)>,
    ui_loading: bool,
    ctx: WebContext,
    engine: Engine,
    worker: mpsc::Sender<Value>,
    last: Option<Value>,
    icon_key: String,
    tip: String,
    quitting: bool,
}

impl App {
    fn send(&self, cmd: Value) {
        let _ = self.worker.send(cmd);
    }

    fn lights(&self) -> Vec<Value> {
        self.last.as_ref().and_then(|v| v["lights"].as_array().cloned()).unwrap_or_default()
    }

    fn active_sync(&self) -> String {
        self.last.as_ref().and_then(|v| v["active_sync"].as_str().map(String::from)).unwrap_or_default()
    }

    fn open(&mut self, target: &EventLoopWindowTarget<UserEvent>) {
        if let Some((w, _)) = &self.ui {
            w.set_visible(true);
            w.set_minimized(false);
            w.set_focus();
            return;
        }
        let icon = tao::window::Icon::from_rgba(icon::orb(64, &icon::BRAND, 1.0, false), 64, 64).ok();
        let Ok(window) = WindowBuilder::new()
            .with_title("Glowbo")
            .with_visible(false)
            .with_min_inner_size(LogicalSize::new(420.0, 560.0))
            .with_theme(Some(Theme::Dark))
            .with_window_icon(icon)
            .with_background_color(BG)
            .build(target)
        else {
            return;
        };
        // Where it was left last time; otherwise a size that suits the monitor, centred.
        if let Some((pos, size)) = load_geometry() {
            window.set_inner_size(size);
            window.set_outer_position(pos);
        } else if let Some(m) = target.primary_monitor() {
            let (ms, mp) = (m.size(), m.position());
            let size = PhysicalSize::new((ms.width as f64 * 0.62) as u32, (ms.height as f64 * 0.8) as u32);
            window.set_inner_size(size);
            window.set_outer_position(PhysicalPosition::new(
                mp.x + (ms.width as i32 - size.width as i32) / 2,
                mp.y + (ms.height as i32 - size.height as i32) / 2,
            ));
        }
        let live = self.last.is_some();
        let builder = WebViewBuilder::new_with_web_context(&mut self.ctx).with_background_color(BG);
        let builder = if live {
            builder.with_url(format!("http://{}/", api::HOST))
        } else {
            builder.with_html(LOADING_HTML)
        };
        if let Ok(webview) = builder.build(&window) {
            window.set_visible(true);
            window.set_focus();
            self.ui = Some((window, webview));
            self.ui_loading = !live;
            self.fit_zoom();
        }
    }

    /// Scale the page with the window: the UI gets DESIGN_WIDTH CSS px across, never
    /// smaller than 100 % and never bigger than the user's own Windows text size.
    fn fit_zoom(&self) {
        let Some((w, wv)) = &self.ui else { return };
        let width = f64::from(w.inner_size().width);
        let dpi = w.scale_factor();
        let raster = dpi * text_scale(); // what WebView2 applies by itself
        let wanted = (width / DESIGN_WIDTH).clamp(dpi, raster.max(dpi));
        let _ = wv.zoom(wanted / raster);
    }

    fn close_window(&mut self) {
        if let Some((w, _)) = &self.ui {
            save_geometry(w);
        }
        self.ui = None; // destroy, not hide: WebView2 costs ~100 MB while it exists
        self.ui_loading = false;
    }

    fn set_icon(&mut self, colors: &[[f32; 3]], level: f32, alert: bool) {
        let key = format!("{colors:?}|{:.0}|{alert}", level * 20.0);
        if key == self.icon_key {
            return;
        }
        self.icon_key = key;
        if let (Some(tray), Ok(icon)) = (
            &self.tray,
            tray_icon::Icon::from_rgba(icon::orb(TRAY_PX, colors, level, alert), TRAY_PX, TRAY_PX),
        ) {
            let _ = tray.set_icon(Some(icon));
        }
    }

    fn set_tip(&mut self, tip: String) {
        if tip != self.tip {
            if let Some(tray) = &self.tray {
                let _ = tray.set_tooltip(Some(&tip));
            }
            self.tip = tip;
        }
    }

    fn on_state(&mut self, state: Option<Value>, flow: &mut ControlFlow) {
        // Supervise the engine process we started.
        if let Some(code) = self.engine.exited() {
            if state.is_some() {
                // Another copy of the engine is already serving; nothing to do.
            } else if code == 0 && self.engine.started.elapsed() > Duration::from_secs(10) {
                // Clean exit after running a while: someone pressed Quit in the web UI.
                self.close_window();
                self.tray = None;
                *flow = ControlFlow::Exit;
                return;
            } else if !self.quitting {
                self.engine.restarts.retain(|t| t.elapsed() < Duration::from_secs(600));
                if self.engine.restarts.len() < 5 {
                    self.engine.restarts.push(Instant::now());
                    let _ = self.engine.start();
                }
            }
        }

        let Some(v) = state else {
            self.last = None;
            let crashing = self.engine.restarts.len() >= 5;
            let text = if self.engine.child.is_some() {
                "Starting the light engine…"
            } else if crashing {
                "The engine keeps crashing · see glowbo.log"
            } else {
                "Engine stopped · click to start"
            };
            self.items.status.set_text(text);
            self.items.status.set_enabled(self.engine.child.is_none());
            self.items.power.set_enabled(false);
            self.set_icon(&[], 0.0, self.engine.child.is_none());
            self.set_tip(format!("Glowbo\n{text}"));
            return;
        };

        let lights = v["lights"].as_array().cloned().unwrap_or_default();
        let n = lights.len();
        let status = |l: &Value| l["status"].as_str().unwrap_or("").to_string();
        let up = lights.iter().filter(|l| status(l) == "connected").count();
        let held = lights.iter().any(|l| matches!(status(l).as_str(), "connected" | "connecting"));
        let on: Vec<&Value> = lights.iter().filter(|l| l["on"] == true).collect();
        let active = v["active_sync"].as_str().unwrap_or("").to_string();

        let mut text = match (n, held) {
            (0, _) => "No lights yet".to_string(),
            (_, false) => format!("Released to phone ({n} light{})", if n == 1 { "" } else { "s" }),
            _ => format!("{up} of {n} lights connected"),
        };
        let mood_name = v["mood"]["current"]["name"].as_str().unwrap_or("mood").to_string();
        let activity = match active.as_str() {
            "" => String::new(),
            "mood" => format!("Playing {mood_name}"),
            other => format!("{}{} sync on", other[..1].to_uppercase(), &other[1..]),
        };
        if !activity.is_empty() {
            text.push_str(&format!(" · {activity}"));
        }
        self.items.status.set_text(&text);
        self.items.status.set_enabled(false);
        self.items.power.set_text(if on.is_empty() { "Turn all on" } else { "Turn all off" });
        self.items.power.set_enabled(n > 0);
        self.items.screen.set_checked(active == "screen");
        self.items.music.set_checked(active == "music");
        self.items.release.set_text(if held || n == 0 { "Release to phone" } else { "Connect lights" });

        let colors: Vec<[f32; 3]> = on
            .iter()
            .filter_map(|l| {
                let c = l["rgb"].as_array()?;
                // Quantised so tiny colour drift doesn't redraw the icon every poll.
                let ch = |i: usize| c.get(i).and_then(Value::as_f64).map(|v| (v as f32 / 16.0).round() * 16.0);
                Some([ch(0)?, ch(1)?, ch(2)?])
            })
            .collect();
        let level = if on.is_empty() {
            0.0
        } else {
            on.iter().map(|l| l["bri"].as_f64().unwrap_or(0.0) as f32).sum::<f32>() / on.len() as f32 / 254.0
        };
        let alert = lights.iter().any(|l| status(l) == "offline");
        self.set_icon(&colors, level, alert);

        let mut tip = String::from("Glowbo");
        for l in &lights {
            let name = l["name"].as_str().unwrap_or("Light");
            let what = match status(l).as_str() {
                "offline" => "can't reach it".to_string(),
                "released" if l["on"].is_null() => "released".to_string(),
                _ if l["on"] == true => format!("{}%", (l["bri"].as_f64().unwrap_or(0.0) / 2.54).round()),
                _ => "off".to_string(),
            };
            tip.push_str(&format!("\n{name}: {what}"));
        }
        if !activity.is_empty() {
            tip.push_str(&format!("\n{activity}"));
        }
        clip_tip(&mut tip);
        self.set_tip(tip);

        if self.ui_loading {
            if let Some((_, wv)) = &self.ui {
                let _ = wv.load_url(&format!("http://{}/", api::HOST));
            }
            self.ui_loading = false;
        }
        self.last = Some(v);
    }

    fn on_menu(&mut self, id: &str, target: &EventLoopWindowTarget<UserEvent>, flow: &mut ControlFlow) {
        let active = self.active_sync();
        match id {
            "open" => self.open(target),
            "status" => {
                if self.engine.child.is_none() {
                    self.engine.restarts.clear();
                    if let Err(e) = self.engine.start() {
                        self.items.status.set_text(e);
                    }
                }
            }
            "power" => {
                let any_on = self.lights().iter().any(|l| l["on"] == true);
                self.send(json!({"type": "set", "ids": "all", "on": !any_on, "transition_ms": 400}));
            }
            "screen" | "music" => {
                let mode = if active == id { "off" } else { id };
                self.send(json!({"type": "sync", "mode": mode}));
            }
            "mood_surprise" => self.send(json!({"type": "mood", "surprise": true})),
            "mood_stop" => {
                if active == "mood" {
                    self.send(json!({"type": "sync", "mode": "off"}));
                }
            }
            s if s.starts_with("mood:") => self.send(json!({"type": "mood", "id": &s[5..]})),
            "release" => {
                let held = self
                    .lights()
                    .iter()
                    .any(|l| matches!(l["status"].as_str(), Some("connected" | "connecting")));
                self.send(json!({"type": if held { "release" } else { "connect" }}));
            }
            "quit" => {
                self.quitting = true;
                api::command(&json!({"type": "quit"}));
                self.engine.wait(Duration::from_secs(8));
                self.close_window();
                self.tray = None;
                *flow = ControlFlow::Exit;
            }
            s if s.starts_with("scene:") => {
                let Some((_, parts)) = s[6..].parse::<usize>().ok().and_then(|i| scenes().into_iter().nth(i)) else {
                    return;
                };
                if !active.is_empty() {
                    self.send(json!({"type": "sync", "mode": "off", "restore": false}));
                }
                for (i, light) in self.lights().iter().enumerate() {
                    let mut cmd = json!({"type": "set", "ids": [light["address"]], "on": true, "transition_ms": 900});
                    if let (Some(obj), Some(part)) = (cmd.as_object_mut(), parts[i % parts.len()].as_object()) {
                        obj.extend(part.clone());
                    }
                    self.send(cmd);
                }
            }
            _ => {}
        }
    }
}

/// Windows tooltips hold 127 UTF-16 units. Cut on a character boundary (names can be "Café").
fn clip_tip(tip: &mut String) {
    let mut units = 0;
    if let Some((end, _)) = tip.char_indices().find(|&(_, c)| {
        units += c.len_utf16();
        units > 127
    }) {
        tip.truncate(end);
    }
}

fn main() {
    let hidden = std::env::args().any(|a| a == "--hidden");

    // Single instance: if a tray is already running, ask it to show itself and leave.
    let listener = match TcpListener::bind(SHOW_ADDR) {
        Ok(l) => l,
        Err(_) => {
            if !hidden {
                if let Ok(mut s) = TcpStream::connect(SHOW_ADDR) {
                    let _ = s.write_all(SHOW_MAGIC);
                }
            }
            return;
        }
    };

    let event_loop = EventLoopBuilder::<UserEvent>::with_user_event().build();

    let proxy = event_loop.create_proxy();
    thread::spawn(move || {
        for mut conn in listener.incoming().flatten() {
            let _ = conn.set_read_timeout(Some(Duration::from_millis(500)));
            let mut got = [0u8; 12];
            if conn.read_exact(&mut got).is_ok() && &got == SHOW_MAGIC {
                let _ = proxy.send_event(UserEvent::Show);
            }
        }
    });
    let proxy = event_loop.create_proxy();
    TrayIconEvent::set_event_handler(Some(move |e| {
        let _ = proxy.send_event(UserEvent::Tray(e));
    }));
    let proxy = event_loop.create_proxy();
    MenuEvent::set_event_handler(Some(Arc::new(move |e| {
        let _ = proxy.send_event(UserEvent::Menu(e));
    })));
    let proxy: EventLoopProxy<UserEvent> = event_loop.create_proxy();
    thread::spawn(move || {
        let mut have_moods = false;
        loop {
            let state = api::state();
            if state.is_some() && !have_moods {
                if let Some(list) = api::moods() {
                    have_moods = proxy.send_event(UserEvent::Moods(list)).is_ok();
                }
            }
            if proxy.send_event(UserEvent::State(state)).is_err() {
                break;
            }
            thread::sleep(Duration::from_millis(1500));
        }
    });

    // Commands go through one worker thread so they reach the engine in order.
    let (worker, jobs) = mpsc::channel::<Value>();
    thread::spawn(move || {
        for cmd in jobs {
            api::command(&cmd);
        }
    });

    let data_dir = std::env::var_os("LOCALAPPDATA").map(|d| PathBuf::from(d).join("Glowbo").join("WebView2"));
    let (menu, items) = build_menu();
    let mut menu = Some(menu);
    let mut app = App {
        tray: None,
        items,
        ui: None,
        ui_loading: false,
        ctx: WebContext::new(data_dir),
        engine: Engine { root: find_root(), child: None, started: Instant::now(), restarts: Vec::new() },
        worker,
        last: None,
        icon_key: String::new(),
        tip: String::new(),
        quitting: false,
    };

    event_loop.run(move |event, target, flow| {
        *flow = ControlFlow::Wait;
        match event {
            Event::NewEvents(StartCause::Init) => {
                let icon = tray_icon::Icon::from_rgba(icon::orb(TRAY_PX, &icon::BRAND, 1.0, false), TRAY_PX, TRAY_PX).ok();
                let mut b = TrayIconBuilder::new()
                    .with_tooltip("Glowbo")
                    .with_menu_on_left_click(false)
                    .with_menu(Box::new(menu.take().expect("menu")));
                if let Some(icon) = icon {
                    b = b.with_icon(icon);
                }
                app.tray = b.build().ok();
                if api::state().is_none() {
                    if let Err(e) = app.engine.start() {
                        app.items.status.set_text(e);
                        app.items.status.set_enabled(true);
                    }
                }
                if !hidden {
                    app.open(target);
                }
            }
            Event::UserEvent(UserEvent::State(s)) => app.on_state(s, flow),
            Event::UserEvent(UserEvent::Moods(list)) => fill_moods(&mut app.items, &list),
            Event::UserEvent(UserEvent::Tray(TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            })) => app.open(target),
            Event::UserEvent(UserEvent::Tray(_)) => {}
            Event::UserEvent(UserEvent::Menu(e)) => {
                let id = e.id.0.clone();
                app.on_menu(&id, target, flow);
            }
            Event::UserEvent(UserEvent::Show) => app.open(target),
            Event::WindowEvent { event: WindowEvent::CloseRequested, .. } => app.close_window(),
            Event::WindowEvent { event: WindowEvent::Resized(_) | WindowEvent::ScaleFactorChanged { .. }, .. } => {
                app.fit_zoom()
            }
            _ => {}
        }
    });
}
