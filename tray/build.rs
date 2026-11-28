fn main() {
    // Embeds glowbo.ico as the exe's icon (Explorer, Startup shortcut, Task Manager).
    println!("cargo:rerun-if-changed=glowbo.rc");
    println!("cargo:rerun-if-changed=glowbo.ico");
    if let Err(e) = embed_resource::compile("glowbo.rc", embed_resource::NONE).manifest_optional() {
        println!("cargo:warning=exe icon not embedded: {e:?}");
    }
}
