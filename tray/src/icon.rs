//! The Glowbo orb, drawn in code so the tray icon can glow the lights' actual colours.

use std::f32::consts::PI;

pub const BRAND: [[f32; 3]; 3] = [[167.0, 139.0, 250.0], [34.0, 211.0, 238.0], [244.0, 114.0, 182.0]];
const OFF: [f32; 3] = [92.0, 92.0, 108.0];

/// RGBA pixels for a `size`x`size` orb.
/// `colors`: one per lit bulb (blended around the orb); empty = everything off (grey).
/// `level`: 0..1 average brightness, dims the orb a little for dim rooms.
/// `alert`: draw a small red dot (engine down / a bulb unreachable).
pub fn orb(size: u32, colors: &[[f32; 3]], level: f32, alert: bool) -> Vec<u8> {
    let n = size as f32;
    let c = (n - 1.0) / 2.0;
    let radius = n * 0.44;
    let mut out = vec![0u8; (size * size * 4) as usize];
    let palette: Vec<[f32; 3]> = if colors.is_empty() { vec![OFF] } else { colors.to_vec() };
    let gain = if colors.is_empty() { 1.0 } else { 0.55 + 0.45 * level.clamp(0.0, 1.0) };
    let hl = (c - radius * 0.35, c - radius * 0.4); // highlight, top-left
    for y in 0..size {
        for x in 0..size {
            let (fx, fy) = (x as f32, y as f32);
            let (dx, dy) = (fx - c, fy - c);
            let d = (dx * dx + dy * dy).sqrt();
            let alpha = (radius - d + 0.5).clamp(0.0, 1.0);
            if alpha <= 0.0 {
                continue;
            }
            // Colour: blend the palette around the circle (conic), so two bulbs = two halves.
            let t = ((dy.atan2(dx) / (2.0 * PI)) + 1.25) % 1.0 * palette.len() as f32;
            let i = t.floor() as usize % palette.len();
            let j = (i + 1) % palette.len();
            let f = t - t.floor();
            let mut col = [0f32; 3];
            for k in 0..3 {
                col[k] = (palette[i][k] * (1.0 - f) + palette[j][k] * f) * gain;
            }
            // Soft highlight and a darker rim for depth and contrast on light taskbars.
            let h = (((fx - hl.0).powi(2) + (fy - hl.1).powi(2)).sqrt() / (radius * 0.75)).min(1.0);
            let shine = (1.0 - h).powi(2) * 0.45;
            let rim = ((d / radius - 0.82) / 0.18).clamp(0.0, 1.0) * 0.35;
            let o = ((y * size + x) * 4) as usize;
            for k in 0..3 {
                let v = col[k] * (1.0 - shine) + 255.0 * shine;
                out[o + k] = (v * (1.0 - rim)).clamp(0.0, 255.0) as u8;
            }
            out[o + 3] = (alpha * 255.0) as u8;
        }
    }
    if alert {
        let (ax, ay, ar) = (n * 0.78, n * 0.78, n * 0.2);
        for y in 0..size {
            for x in 0..size {
                let d = ((x as f32 - ax).powi(2) + (y as f32 - ay).powi(2)).sqrt();
                let a = (ar - d + 0.5).clamp(0.0, 1.0);
                if a > 0.0 {
                    let o = ((y * size + x) * 4) as usize;
                    let ring = d > ar - n * 0.06;
                    let (r, g, b) = if ring { (20.0, 20.0, 26.0) } else { (248.0, 113.0, 113.0) };
                    let old_a = out[o + 3] as f32 / 255.0;
                    out[o] = (r * a + out[o] as f32 * (1.0 - a)) as u8;
                    out[o + 1] = (g * a + out[o + 1] as f32 * (1.0 - a)) as u8;
                    out[o + 2] = (b * a + out[o + 2] as f32 * (1.0 - a)) as u8;
                    out[o + 3] = ((a + old_a * (1.0 - a)) * 255.0) as u8;
                }
            }
        }
    }
    out
}
