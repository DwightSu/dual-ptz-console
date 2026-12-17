"""Configuration for the Dual-Camera ONVIF PTZ, Light, RTSP, and Two-Way Audio Console."""

SERVER_HOST = "0.0.0.0"
SERVER_PORT = 8088

CAMERAS = {
    "visible": {
        "name": "可见光变焦相机",
        "ip": "192.168.1.68",
        "port": 80,
        "rtsp_port": 554,
        "username": "admin",
        "password": "sshw1212",
        "has_pan_tilt": False,
        "has_zoom": True,
        "has_supplement_light": True,
        "has_audio": True,
        "default_profile": "sub",
        "fallback_rtsp": {
            "main": "rtsp://192.168.1.68:554/Streaming/Channels/101",
            "sub": "rtsp://192.168.1.68:554/Streaming/Channels/102",
        },
    },
    "thermal": {
        "name": "测温热像仪云台",
        "ip": "192.168.1.64",
        "port": 80,
        "rtsp_port": 554,
        "username": "admin",
        "password": "sshw1212",
        "has_pan_tilt": True,
        "has_zoom": True,
        "has_supplement_light": False,
        "has_audio": False,
        "default_profile": "main",
        "fallback_rtsp": {
            "main": "rtsp://192.168.1.64:554/Streaming/Channels/101",
            "sub": "rtsp://192.168.1.64:554/Streaming/Channels/102",
        },
    },
}
