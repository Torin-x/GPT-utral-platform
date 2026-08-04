use clap::{Parser, Subcommand};
use ideal_link_extractor_rust::{
    extract_ideal_link_with_progress, ExtractInput, ExtractOutput, ProgressSink, ReqwestTransport,
    Step,
};
use serde_json::{json, Value};
use std::{fs, net::SocketAddr, path::PathBuf, process::ExitCode, sync::Arc};

#[derive(Debug, Parser)]
#[command(name = "ideal-link-extractor-rust")]
struct Cli {
    #[command(subcommand)]
    command: Command,
}

#[derive(Debug, Subcommand)]
enum Command {
    /// Run the CDK-gated browser HTTP UI (production path)
    Serve {
        #[arg(long, default_value = "127.0.0.1:8793")]
        listen: SocketAddr,
    },
    /// Local one-shot extraction for the shared WebUI (no CDK / no queue)
    Extract {
        /// Path to a file containing the ChatGPT access token (or full session JSON)
        #[arg(long = "access-token-file", value_name = "ACCESS_TOKEN_FILE")]
        access_token_file: PathBuf,
        /// Sticky multi-region proxy. Stage code rewrites region to NL for checkout/provider
        #[arg(long)]
        proxy: String,
        /// Optional separate sticky template for promo update (rewritten to VN/BR)
        #[arg(long = "promotion-proxy", default_value = "")]
        promotion_proxy: String,
        #[arg(long = "base-url", default_value = "")]
        base_url: String,
        #[arg(long = "link-type", default_value = "ideal")]
        link_type: String,
        /// Optional path to write the same JSON result
        #[arg(long = "out-json")]
        out_json: Option<PathBuf>,
    },
}

fn emit_step(step: Step) {
    // Stream progress on stdout so the Python wrapper can forward live logs.
    println!(
        "[ideal-cli] step={} status={} detail={}",
        step.name,
        step.status,
        truncate(&step.detail, 180)
    );
}

fn truncate(text: &str, max: usize) -> String {
    let t = text.replace('\n', " ");
    if t.chars().count() <= max {
        return t;
    }
    t.chars().take(max.saturating_sub(1)).collect::<String>() + "…"
}

fn read_access_token(path: &PathBuf) -> Result<String, String> {
    let raw = fs::read_to_string(path).map_err(|error| {
        format!(
            "failed to read access token file {}: {error}",
            path.display()
        )
    })?;
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err("access token file is empty".to_string());
    }
    Ok(trimmed.to_string())
}

fn success_json(output: &ExtractOutput) -> Value {
    json!({
        "ok": true,
        "mode": "ideal",
        "stage": "ideal_ok",
        "final_ideal_link": output.long_url,
        "long_url": output.long_url,
        "provider_redirect_url": output.provider_redirect_url,
        "stripe_redirect_url": output.stripe_redirect_url,
        "amount": output.amount,
        "amount_display": output.amount_display,
        "payment_method_id": output.payment_method_id,
        "cs_id": output.cs_id,
        "billing_country": output.billing_country,
        "currency": output.currency,
        "provider_error": output.provider_error,
        "fallback": output.fallback,
        "config": output.config,
        "steps": output.steps,
    })
}

fn error_json(error: &str) -> Value {
    json!({
        "ok": false,
        "mode": "ideal",
        "stage": "ideal_extract_error",
        "error": error,
        "final_ideal_link": "",
        "long_url": "",
        "provider_redirect_url": "",
        "stripe_redirect_url": "",
        "amount": "",
        "amount_display": "",
        "payment_method_id": "",
        "cs_id": "",
        "provider_error": error,
    })
}

fn write_out_json(path: &Option<PathBuf>, value: &Value) {
    if let Some(path) = path {
        if let Some(parent) = path.parent() {
            let _ = fs::create_dir_all(parent);
        }
        if let Err(error) = fs::write(path, value.to_string()) {
            eprintln!(
                "[ideal-cli] failed to write out-json {}: {error}",
                path.display()
            );
        }
    }
}

#[tokio::main]
async fn main() -> ExitCode {
    let cli = Cli::parse();
    match cli.command {
        Command::Serve { listen } => {
            let listener = match tokio::net::TcpListener::bind(listen).await {
                Ok(listener) => listener,
                Err(error) => {
                    eprintln!("failed to bind {listen}: {error}");
                    return ExitCode::from(2);
                }
            };
            println!("serving http://{listen}");
            match axum::serve(listener, ideal_link_extractor_rust::app_router().await).await {
                Ok(()) => ExitCode::SUCCESS,
                Err(error) => {
                    eprintln!("server failed: {error}");
                    ExitCode::from(1)
                }
            }
        }
        Command::Extract {
            access_token_file,
            proxy,
            promotion_proxy,
            base_url,
            link_type,
            out_json,
        } => {
            if proxy.trim().is_empty() {
                let payload = error_json("--proxy is required");
                println!("{}", payload);
                write_out_json(&out_json, &payload);
                return ExitCode::from(2);
            }
            let access_token = match read_access_token(&access_token_file) {
                Ok(token) => token,
                Err(error) => {
                    let payload = error_json(&error);
                    println!("{}", payload);
                    write_out_json(&out_json, &payload);
                    return ExitCode::from(2);
                }
            };
            if link_type.trim().to_ascii_lowercase() != "ideal" {
                eprintln!(
                    "[ideal-cli] link_type={link_type:?} not ideal; local CLI currently runs the ideal extractor path"
                );
            }
            let promo_set = !promotion_proxy.trim().is_empty();
            println!(
                "[ideal-cli] starting local extract (no CDK); original NL→VN→NL path; promo_proxy={}",
                if promo_set { "set" } else { "same as --proxy" }
            );
            let progress: ProgressSink = Arc::new(emit_step);
            let mut transport = match ReqwestTransport::new(&proxy) {
                Ok(transport) => transport,
                Err(error) => {
                    let payload = error_json(&error.to_string());
                    println!("{}", payload);
                    write_out_json(&out_json, &payload);
                    return ExitCode::from(3);
                }
            };
            let input = ExtractInput {
                access_token,
                proxy,
                promotion_proxy,
                base_url,
                link_type: "ideal".to_string(),
            };
            match extract_ideal_link_with_progress(&mut transport, input, Some(progress)).await {
                Ok(output) if output.ok && !output.long_url.trim().is_empty() => {
                    let payload = success_json(&output);
                    println!(
                        "[ideal-cli] ok long_url={}",
                        truncate(&output.long_url, 120)
                    );
                    println!("{}", payload);
                    write_out_json(&out_json, &payload);
                    ExitCode::SUCCESS
                }
                Ok(output) => {
                    let err = if output.provider_error.trim().is_empty() {
                        "finished without usable link".to_string()
                    } else {
                        output.provider_error.clone()
                    };
                    let mut payload = error_json(&err);
                    if let Value::Object(ref mut map) = payload {
                        map.insert("cs_id".into(), json!(output.cs_id));
                        map.insert("amount".into(), json!(output.amount));
                        map.insert("payment_method_id".into(), json!(output.payment_method_id));
                        map.insert("steps".into(), json!(output.steps));
                    }
                    println!(
                        "[ideal-cli] finished without usable link provider_error={}",
                        truncate(&err, 160)
                    );
                    println!("{}", payload);
                    write_out_json(&out_json, &payload);
                    ExitCode::from(3)
                }
                Err(error) => {
                    let payload = error_json(&error.to_string());
                    println!(
                        "[ideal-cli] extract failed: {}",
                        truncate(&error.to_string(), 200)
                    );
                    println!("{}", payload);
                    write_out_json(&out_json, &payload);
                    ExitCode::from(3)
                }
            }
        }
    }
}
