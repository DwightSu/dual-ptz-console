# 双目云台 ONVIF 控制台 (Dual-Camera ONVIF Console)

本地轻量级双目摄像头网页控制台，集成 `192.168.1.68`（可见光变焦相机）与 `192.168.1.64`（测温热像仪云台）的以下功能：

- **ONVIF 云台控制 (PTZ)**：8 方向连续移动、停止、光学变倍、速度调节、键盘 `WASD`/方向键控制、ONVIF 预置点管理（调用 / 保存 / 删除）。
- **白光补光灯控制**：无黑夜切换（保持 `IrcutFilterType=auto` 彩色画面），通过配置 `supplementLight`（`colorVuWhiteLight`）+ 触发 `PTZCtrl/channels/1/auxcontrols/1` 实现直接开/关白光灯与亮度调节。
- **双路 RTSP 实时视频流与抓拍**：基于 OpenCV FFmpeg TCP 低延迟拉流转发为浏览器 MJPEG 实时画面，支持主/子码流切换、单帧抓拍下载与全屏显示。
- **双向语音对讲**：基于 `.68` ONVIF RTSP Backchannel（`Require: www.onvif.org/ver20/backchannel`），下行 `PCMA/8000` 解码播放，上行浏览器麦克风采集降采样为 `8000 Hz PCMU` 推流，支持按住喊话（PTT）、锁定对讲、监听及相机喇叭/麦敏音量调节。

## 文件结构

- `config.py`：相机 IP、凭据、RTSP 回退地址及服务端端口配置
- `onvif_client.py`：ONVIF SOAP (WS-Security + 时钟偏移同步) 与 ISAPI 控制客户端
- `rtsp_video.py`：多线程 RTSP 拉流、MJPEG 转发与抓拍管理
- `rtsp_audio.py`：ONVIF RTSP Backchannel 双向语音引擎与 G.711 A-law/u-law 编解码
- `server.py`：Python `asyncio` HTTP/1.1 + RFC 6455 WebSocket 服务端（默认监听 `0.0.0.0:8088`）
- `static/index.html`：单文件离线前端控制台页面
- `启动双目云台控制台.cmd`：Windows 一键启动脚本

## 启动方式

依赖 Python 3（需安装 `requests`、`opencv-python`、`numpy`）：

```bash
python server.py
```

或在 Windows 中直接双击 `启动双目云台控制台.cmd`，然后在浏览器访问：

`http://127.0.0.1:8088`
