use tauri::webview::{PermissionKind, PermissionResponse};

#[tauri::command]
fn control_token(window: tauri::WebviewWindow) -> Result<String, String> {
  let url = window.url().map_err(|_| "Cannot verify local app origin.".to_string())?;
  let local_dev = url.scheme() == "http"
    && matches!(url.host_str(), Some("localhost") | Some("127.0.0.1"))
    && url.port() == Some(3000);
  let local_app = (url.scheme() == "tauri" && url.host_str() == Some("localhost"))
    || (matches!(url.scheme(), "http" | "https") && url.host_str() == Some("tauri.localhost"));
  if window.label() != "main" || !(local_dev || local_app) {
    return Err("Only the local desktop window can authenticate.".to_string());
  }
  let token = std::env::var("PEKKA_CONTROL_TOKEN")
    .map_err(|_| "Start P.E.K.K.A with run.ps1 to configure authentication.".to_string())?;
  if token.len() < 32 || token.chars().any(char::is_whitespace) {
    return Err("The local control key is invalid. Check the launcher setup.".to_string());
  }
  Ok(token)
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
  tauri::Builder::default()
    .invoke_handler(tauri::generate_handler![control_token])
    .on_permission_request(|_webview, kind| match kind {
      PermissionKind::Microphone => PermissionResponse::Allow,
      _ => PermissionResponse::Default,
    })
    .setup(|app| {
      if cfg!(debug_assertions) {
        app.handle().plugin(
          tauri_plugin_log::Builder::default()
            .level(log::LevelFilter::Info)
            .build(),
        )?;
      }
      Ok(())
    })
    .run(tauri::generate_context!())
    .expect("error while building tauri application");
}
