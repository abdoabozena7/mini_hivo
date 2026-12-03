use std::{fs, path::Path};

const COMMANDS: &[&str] = &[
    "get_runtime_connection",
    "pick_workspace_folder",
    "save_provider_secret",
    "get_provider_secret_status",
    "delete_provider_secret",
    "open_external_safe",
];

/// `generate_context!` and the bundler require these paths to exist. Create inert
/// placeholders on a fresh checkout; real content replaces them in normal builds
/// (`vite build` writes `dist/`, `scripts/build_windows_release.py` stages `resources/`).
fn ensure_placeholders() {
    let dist = Path::new("../dist");
    if !dist.join("index.html").exists() {
        let _ = fs::create_dir_all(dist);
        let _ = fs::write(
            dist.join("index.html"),
            "<!doctype html><meta charset=\"utf-8\"><title>Mini Hivo Desktop</title>\
             <p>Frontend not built. Run <code>npm run build</code> in apps/studio.</p>\n",
        );
    }
    for dir in ["resources/service", "resources/python"] {
        let dir = Path::new(dir);
        if !dir.exists() {
            let _ = fs::create_dir_all(dir);
            let _ = fs::write(
                dir.join("PLACEHOLDER.txt"),
                "Not staged; run scripts/build_windows_release.py.\n",
            );
        }
    }
}

fn main() {
    ensure_placeholders();
    println!("cargo:rerun-if-changed=build.rs");
    println!("cargo:rerun-if-changed=tauri.conf.json");
    println!("cargo:rerun-if-changed=capabilities");

    let app = tauri_build::AppManifest::new().commands(COMMANDS);
    tauri_build::try_build(tauri_build::Attributes::new().app_manifest(app))
        .expect("failed to run tauri-build");
}
