//! root 安卓手机上的后台程序。
//!
//! cloud-rvcd ctl BASE64_JSON   WebUI 发来的请求
//! cloud-rvcd watch             持续输出状态
//! cloud-rvcd daemon            守护进程，负责重启 worker
//! cloud-rvcd worker            连接服务器并管理虚拟麦克风
//! cloud-rvcd stop              停止后台程序，没有运行时返回 1
//! cloud-rvcd boot              开机后由 boot-completed.sh 运行

mod bridge;
mod control;
mod notice;
mod page;
mod worker;

use std::path::PathBuf;

fn module_dir() -> PathBuf {
    std::env::var_os("CLOUD_RVC_MODULE").map_or("/data/adb/modules/cloud_rvc".into(), PathBuf::from)
}

/// 设置、日志和控制套接字，仅 root 可读。
fn data_dir() -> PathBuf {
    std::env::var_os("CLOUD_RVC_DATA").map_or("/data/adb/cloud_rvc".into(), PathBuf::from)
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let args: Vec<&str> = args.iter().map(String::as_str).collect();
    match args[..] {
        ["ctl", request] => control::ctl(request),
        ["watch"] => control::watch(),
        ["daemon"] => control::daemon(),
        ["worker"] => worker::run(),
        ["stop"] => std::process::exit(!control::stop() as i32),
        ["boot"] => worker::boot(),
        _ => {
            eprintln!("usage: cloud-rvcd ctl BASE64_JSON | watch | daemon | worker | stop | boot");
            std::process::exit(2);
        }
    }
}
