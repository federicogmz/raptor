fn main() {
    let app_manifest = tauri_build::AppManifest::new().commands(&[
        "pick_directory",
        "open_in_file_manager",
        "get_desktop_info",
        "retry_boot",
    ]);
    tauri_build::try_build(tauri_build::Attributes::new().app_manifest(app_manifest))
        .expect("failed to run tauri-build");
}
