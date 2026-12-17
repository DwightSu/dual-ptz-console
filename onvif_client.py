"""ONVIF SOAP + ISAPI client for dual-camera PTZ, light, presets, and audio config."""

from __future__ import annotations

import base64
import datetime
import hashlib
import html
import os
import re
import threading
import time
from urllib.parse import urlparse, urlunparse
from xml.etree import ElementTree as ET

import requests
from requests.auth import HTTPDigestAuth

import config


def inject_rtsp_credentials(uri: str, username: str, password: str) -> str:
    """Embed username:password into an RTSP URI safely."""
    unescaped = html.unescape(uri.strip())
    parsed = urlparse(unescaped)
    host_port = parsed.hostname or ""
    if parsed.port:
        host_port = f"{host_port}:{parsed.port}"
    netloc = f"{username}:{password}@{host_port}"
    return urlunparse((parsed.scheme or "rtsp", netloc, parsed.path, parsed.params, parsed.query, ""))


class OnvifCamera:
    """Thread-safe ONVIF + ISAPI client for a single IP camera."""

    def __init__(self, key: str, cfg: dict):
        self.key = key
        self.cfg = cfg
        self.ip: str = cfg["ip"]
        self.port: int = cfg.get("port", 80)
        self.username: str = cfg["username"]
        self.password: str = cfg["password"]

        self._lock = threading.Lock()
        self._session = requests.Session()
        # Crucial on Windows hosts running TUN/HTTP proxies so LAN traffic stays direct.
        self._session.trust_env = False
        self._digest = HTTPDigestAuth(self.username, self.password)

        self.time_offset: float = 0.0
        self.online: bool = False
        self.onvif_ok: bool = False
        self.last_error: str = ""
        self.device_info: dict = {}
        self.services: dict[str, str] = {}
        self.profiles: list[dict] = []
        self.stream_uris: dict[str, str] = {}
        self.video_source_token: str = "VideoSource_1"
        self.relay_tokens: list[str] = []
        self.ptz_aux_states: dict[int, bool] = {1: False, 2: False}

    @property
    def base_http(self) -> str:
        return f"http://{self.ip}:{self.port}" if self.port != 80 else f"http://{self.ip}"

    def _wsse_header(self) -> str:
        nonce = os.urandom(16)
        created_dt = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=self.time_offset)
        created = created_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        digest = base64.b64encode(
            hashlib.sha1(nonce + created.encode("utf-8") + self.password.encode("utf-8")).digest()
        ).decode("ascii")
        nonce_b64 = base64.b64encode(nonce).decode("ascii")
        return (
            "<s:Header>"
            '<Security s:mustUnderstand="1" xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd">'
            "<UsernameToken>"
            f"<Username>{html.escape(self.username)}</Username>"
            '<Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest">'
            f"{digest}</Password>"
            '<Nonce EncodingType="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary">'
            f"{nonce_b64}</Nonce>"
            '<Created xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">'
            f"{created}</Created>"
            "</UsernameToken>"
            "</Security>"
            "</s:Header>"
        )

    def soap_call(self, url: str, body_xml: str, auth: bool = True, timeout: float = 4.0) -> tuple[int, str]:
        """Send an ONVIF SOAP 1.2 request with WS-Security digest authentication."""
        hdr = self._wsse_header() if auth else ""
        envelope = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
            f"{hdr}<s:Body>{body_xml}</s:Body></s:Envelope>"
        )
        headers = {"Content-Type": "application/soap+xml; charset=utf-8"}
        with self._lock:
            resp = self._session.post(url, data=envelope.encode("utf-8"), headers=headers, timeout=timeout)
            if resp.status_code == 401 and auth:
                resp = self._session.post(
                    url, data=envelope.encode("utf-8"), headers=headers, auth=self._digest, timeout=timeout
                )
        return resp.status_code, resp.text

    def isapi_request(self, method: str, path: str, body: str | None = None, timeout: float = 4.0) -> tuple[int, str]:
        """Send an authenticated ISAPI HTTP request."""
        url = f"{self.base_http}{path}"
        headers = {"Content-Type": "application/xml"} if body is not None else {}
        data = body.encode("utf-8") if body is not None else None
        with self._lock:
            resp = self._session.request(method, url, data=data, headers=headers, auth=self._digest, timeout=timeout)
        return resp.status_code, resp.text

    def ensure_onvif_enabled(self) -> bool:
        """Ensure ONVIF integration and the admin ONVIF user are enabled via ISAPI."""
        code, txt = self.isapi_request("GET", "/ISAPI/System/Network/Integrate")
        if code != 200:
            return False
        onvif_section = txt.split("<ISAPI>")[0]
        if "<enable>false</enable>" in onvif_section:
            has_assoc = "<associateAdminAccount>" in txt
            assoc_xml = "<associateAdminAccount>false</associateAdminAccount>" if has_assoc else ""
            # Note: .64 rejects <ISAPI> in PUT Integrate, so only send <ONVIF>.
            put_xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<Integrate version="2.0" xmlns="http://www.std-cgi.com/ver20/XMLSchema">'
                "<ONVIF><enable>true</enable><certificateType>digest/WSSE</certificateType>"
                f"<timeVerifyEnabled>false</timeVerifyEnabled>{assoc_xml}</ONVIF>"
                "</Integrate>"
            )
            c2, _ = self.isapi_request("PUT", "/ISAPI/System/Network/Integrate", put_xml)
            if c2 not in (200, 201):
                return False

        c_u, u_txt = self.isapi_request("GET", "/ISAPI/Security/ONVIF/users")
        if c_u == 200 and f"<userName>{self.username}</userName>" not in u_txt:
            user_xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<User version="2.0" xmlns="http://www.std-cgi.com/ver20/XMLSchema">'
                f"<id>1</id><userName>{html.escape(self.username)}</userName>"
                f"<password>{html.escape(self.password)}</password>"
                "<userType>administrator</userType></User>"
            )
            c_post, _ = self.isapi_request("POST", "/ISAPI/Security/ONVIF/users", user_xml)
            if c_post not in (200, 201):
                self.isapi_request("PUT", "/ISAPI/Security/ONVIF/users/1", user_xml)
        return True

    def sync_time(self) -> float:
        """Synchronize UTC offset from the camera's ONVIF GetSystemDateAndTime."""
        dev_url = f"{self.base_http}/onvif/device_service"
        code, txt = self.soap_call(
            dev_url, '<GetSystemDateAndTime xmlns="http://www.onvif.org/ver10/device/wsdl"/>', auth=False
        )
        if code != 200:
            raise RuntimeError(f"GetSystemDateAndTime failed ({code})")
        root = ET.fromstring(txt)
        ns = {"tt": "http://www.onvif.org/ver10/schema"}
        utc = root.find(".//tt:UTCDateTime", ns)
        if utc is not None:
            cam_dt = datetime.datetime(
                int(utc.find(".//tt:Year", ns).text),
                int(utc.find(".//tt:Month", ns).text),
                int(utc.find(".//tt:Day", ns).text),
                int(utc.find(".//tt:Hour", ns).text),
                int(utc.find(".//tt:Minute", ns).text),
                int(utc.find(".//tt:Second", ns).text),
                tzinfo=datetime.timezone.utc,
            )
            self.time_offset = (cam_dt - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
        return self.time_offset

    def _svc(self, keyword: str, default_path: str) -> str:
        for ns_uri, xaddr in self.services.items():
            if keyword in ns_uri:
                return xaddr
        return f"{self.base_http}{default_path}"

    def initialize(self) -> dict:
        """Discover ONVIF services, profiles, RTSP stream URIs, and relay outputs."""
        try:
            self.ensure_onvif_enabled()
            self.sync_time()
            dev_url = f"{self.base_http}/onvif/device_service"

            code, txt = self.soap_call(
                dev_url, '<GetDeviceInformation xmlns="http://www.onvif.org/ver10/device/wsdl"/>'
            )
            if code != 200:
                raise RuntimeError(f"GetDeviceInformation failed ({code})")
            info_root = ET.fromstring(txt)
            info = {}
            for tag in ("Manufacturer", "Model", "FirmwareVersion", "SerialNumber", "HardwareId"):
                for el in info_root.iter():
                    if el.tag.endswith(tag) and el.text:
                        info[tag.lower()] = el.text.strip()
            self.device_info = info

            c_s, s_txt = self.soap_call(
                dev_url,
                '<GetServices xmlns="http://www.onvif.org/ver10/device/wsdl"><IncludeCapability>false</IncludeCapability></GetServices>',
            )
            if c_s == 200:
                svcs = {}
                s_root = ET.fromstring(s_txt)
                for svc in s_root.iter():
                    if svc.tag.endswith("}Service") or svc.tag == "Service":
                        ns_vals = [c.text for c in svc if c.tag.endswith("Namespace") and c.text]
                        xa_vals = [c.text for c in svc if c.tag.endswith("XAddr") and c.text]
                        if ns_vals and xa_vals:
                            svcs[ns_vals[0]] = xa_vals[0]
                self.services = svcs

            media_url = self._svc("ver10/media/wsdl", "/onvif/Media")
            c_p, p_txt = self.soap_call(media_url, '<GetProfiles xmlns="http://www.onvif.org/ver10/media/wsdl"/>')
            profiles = []
            if c_p == 200:
                p_root = ET.fromstring(p_txt)
                for prof in p_root.iter():
                    if prof.tag.endswith("}Profiles"):
                        tok = prof.attrib.get("token", "")
                        name_el = [c.text for c in prof if c.tag.endswith("Name") and c.text]
                        for c in prof.iter():
                            if c.tag.endswith("SourceToken") and c.text:
                                self.video_source_token = c.text
                        if tok:
                            profiles.append({"token": tok, "name": name_el[0] if name_el else tok})
            self.profiles = profiles

            uris = {}
            for idx, prof in enumerate(profiles[:2]):
                key_name = "main" if idx == 0 else "sub"
                body = (
                    '<GetStreamUri xmlns="http://www.onvif.org/ver10/media/wsdl">'
                    '<StreamSetup><Stream xmlns="http://www.onvif.org/ver10/schema">RTP-Unicast</Stream>'
                    '<Transport xmlns="http://www.onvif.org/ver10/schema"><Protocol>RTSP</Protocol></Transport>'
                    f"</StreamSetup><ProfileToken>{html.escape(prof['token'])}</ProfileToken></GetStreamUri>"
                )
                c_u, u_txt = self.soap_call(media_url, body)
                if c_u == 200:
                    u_root = ET.fromstring(u_txt)
                    for el in u_root.iter():
                        if el.tag.endswith("}Uri") or el.tag == "Uri":
                            if el.text:
                                uris[key_name] = html.unescape(el.text.strip())
                                break
            self.stream_uris = uris

            # Discover DeviceIO RelayOutputs (for .64 alarm/aux relay control)
            io_url = self._svc("deviceIO/wsdl", "/onvif/DeviceIO")
            c_r, r_txt = self.soap_call(io_url, '<GetRelayOutputs xmlns="http://www.onvif.org/ver10/deviceIO/wsdl"/>')
            if c_r == 200:
                r_root = ET.fromstring(r_txt)
                self.relay_tokens = [
                    el.attrib["token"] for el in r_root.iter() if el.tag.endswith("RelayOutputs") and "token" in el.attrib
                ]

            self.online = True
            self.onvif_ok = True
            self.last_error = ""
        except Exception as exc:
            self.online = False
            self.onvif_ok = False
            self.last_error = str(exc)
        return self.status_dict()

    def get_rtsp_url(self, profile: str = "main", with_credentials: bool = True) -> str:
        """Return ONVIF-discovered RTSP URI (or fallback) for 'main' or 'sub'."""
        raw = self.stream_uris.get(profile) or self.cfg["fallback_rtsp"].get(profile) or self.cfg["fallback_rtsp"]["main"]
        return inject_rtsp_credentials(raw, self.username, self.password) if with_credentials else raw

    @property
    def primary_profile_token(self) -> str:
        return self.profiles[0]["token"] if self.profiles else "Profile_1"

    def continuous_move(self, pan: float = 0.0, tilt: float = 0.0, zoom: float = 0.0) -> dict:
        """Send ONVIF ContinuousMove command."""
        ptz_url = self._svc("ver20/ptz/wsdl", "/onvif/PTZ")
        pan = max(-1.0, min(1.0, float(pan)))
        tilt = max(-1.0, min(1.0, float(tilt)))
        zoom = max(-1.0, min(1.0, float(zoom)))
        pt_xml = f'<PanTilt x="{pan:.3f}" y="{tilt:.3f}" xmlns="http://www.onvif.org/ver10/schema"/>' if (pan or tilt) else ""
        z_xml = f'<Zoom x="{zoom:.3f}" xmlns="http://www.onvif.org/ver10/schema"/>' if zoom else ""
        if not pt_xml and not z_xml:
            return self.stop()
        body = (
            '<ContinuousMove xmlns="http://www.onvif.org/ver20/ptz/wsdl">'
            f"<ProfileToken>{html.escape(self.primary_profile_token)}</ProfileToken>"
            f"<Velocity>{pt_xml}{z_xml}</Velocity>"
            "</ContinuousMove>"
        )
        code, txt = self.soap_call(ptz_url, body)
        return {"ok": code == 200, "code": code, "camera": self.key, "error": "" if code == 200 else txt[:300]}

    def stop(self, pan_tilt: bool = True, zoom: bool = True) -> dict:
        """Send ONVIF PTZ Stop command."""
        ptz_url = self._svc("ver20/ptz/wsdl", "/onvif/PTZ")
        body = (
            '<Stop xmlns="http://www.onvif.org/ver20/ptz/wsdl">'
            f"<ProfileToken>{html.escape(self.primary_profile_token)}</ProfileToken>"
            f"<PanTilt>{'true' if pan_tilt else 'false'}</PanTilt>"
            f"<Zoom>{'true' if zoom else 'false'}</Zoom>"
            "</Stop>"
        )
        code, txt = self.soap_call(ptz_url, body)
        return {"ok": code == 200, "code": code, "camera": self.key, "error": "" if code == 200 else txt[:300]}

    def get_presets(self) -> list[dict]:
        """List ONVIF PTZ presets."""
        ptz_url = self._svc("ver20/ptz/wsdl", "/onvif/PTZ")
        body = f'<GetPresets xmlns="http://www.onvif.org/ver20/ptz/wsdl"><ProfileToken>{html.escape(self.primary_profile_token)}</ProfileToken></GetPresets>'
        code, txt = self.soap_call(ptz_url, body)
        if code != 200:
            return []
        root = ET.fromstring(txt)
        out = []
        for el in root.iter():
            if el.tag.endswith("}Preset"):
                tok = el.attrib.get("token", "")
                names = [c.text for c in el if c.tag.endswith("Name") and c.text]
                out.append({"token": tok, "name": names[0] if names else f"预置点 {tok}"})
        return out

    def goto_preset(self, token: str) -> dict:
        """Move PTZ to an ONVIF preset token."""
        ptz_url = self._svc("ver20/ptz/wsdl", "/onvif/PTZ")
        body = (
            '<GotoPreset xmlns="http://www.onvif.org/ver20/ptz/wsdl">'
            f"<ProfileToken>{html.escape(self.primary_profile_token)}</ProfileToken>"
            f"<PresetToken>{html.escape(str(token))}</PresetToken>"
            "</GotoPreset>"
        )
        code, txt = self.soap_call(ptz_url, body)
        return {"ok": code == 200, "code": code, "camera": self.key, "error": "" if code == 200 else txt[:300]}

    def set_preset(self, name: str, token: str | None = None) -> dict:
        """Save current PTZ position as an ONVIF preset."""
        ptz_url = self._svc("ver20/ptz/wsdl", "/onvif/PTZ")
        tok_xml = f"<PresetToken>{html.escape(str(token))}</PresetToken>" if token else ""
        name_xml = f"<PresetName>{html.escape(name)}</PresetName>" if name else ""
        body = (
            '<SetPreset xmlns="http://www.onvif.org/ver20/ptz/wsdl">'
            f"<ProfileToken>{html.escape(self.primary_profile_token)}</ProfileToken>"
            f"{name_xml}{tok_xml}</SetPreset>"
        )
        code, txt = self.soap_call(ptz_url, body)
        m = re.search(r"<[^>]*PresetToken[^>]*>(.*?)</", txt)
        return {
            "ok": code == 200,
            "code": code,
            "token": m.group(1) if m else token,
            "error": "" if code == 200 else txt[:300],
        }

    def remove_preset(self, token: str) -> dict:
        """Remove an ONVIF preset."""
        ptz_url = self._svc("ver20/ptz/wsdl", "/onvif/PTZ")
        body = (
            '<RemovePreset xmlns="http://www.onvif.org/ver20/ptz/wsdl">'
            f"<ProfileToken>{html.escape(self.primary_profile_token)}</ProfileToken>"
            f"<PresetToken>{html.escape(str(token))}</PresetToken>"
            "</RemovePreset>"
        )
        code, txt = self.soap_call(ptz_url, body)
        return {"ok": code == 200, "code": code, "error": "" if code == 200 else txt[:300]}

    def get_ircut_filter(self) -> str:
        """Read current IrcutFilterType ('day', 'night', 'auto', ...) via ISAPI."""
        code, txt = self.isapi_request("GET", "/ISAPI/Image/channels/1/ircutFilter")
        if code != 200:
            return "unknown"
        m = re.search(r"<IrcutFilterType>(.*?)</IrcutFilterType>", txt)
        return m.group(1).strip() if m else "unknown"

    def set_ircut_filter_mode(self, mode: str) -> dict:
        """Set day/night IR-cut mode ('day', 'night', 'auto') via ISAPI with ONVIF fallback."""
        m = mode.lower()
        if m not in ("day", "night", "auto"):
            return {"ok": False, "error": f"Invalid ircut_mode: {mode}"}
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<IrcutFilter version="2.0" xmlns="http://www.std-cgi.com/ver20/XMLSchema">'
            f"<IrcutFilterType>{m}</IrcutFilterType>"
            "<nightToDayFilterLevel>4</nightToDayFilterLevel>"
            "</IrcutFilter>"
        )
        code, txt = self.isapi_request("PUT", "/ISAPI/Image/channels/1/ircutFilter", xml)
        if code == 200:
            return {"ok": True, "via": "isapi", "ircut_mode": m}
        onvif_map = {"night": "OFF", "day": "ON", "auto": "AUTO"}
        return self.set_ircut_filter(onvif_map[m])

    def get_supplement_light(self) -> dict:
        """Read supplement light settings (supported on visible camera .68)."""
        if not self.cfg.get("has_supplement_light"):
            return {"supported": False}
        code, txt = self.isapi_request("GET", "/ISAPI/Image/channels/1/supplementLight")
        if code != 200:
            return {"supported": True, "ok": False, "error": f"HTTP {code}"}
        root = ET.fromstring(txt)
        def _val(tag: str, default: str = "") -> str:
            for el in root.iter():
                if el.tag.endswith(tag) and el.text is not None:
                    return el.text.strip()
            return default
        return {
            "supported": True,
            "ok": True,
            "mode": _val("supplementLightMode", "close"),
            "white_brightness": int(_val("whiteLightBrightness", "50")),
            "ir_brightness": int(_val("irLightBrightness", "50")),
            "ircut_mode": self.get_ircut_filter(),
        }

    def set_supplement_light(
        self, mode: str, white_brightness: int = 50, ir_brightness: int = 50, force_night: bool = False
    ) -> dict:
        """Set supplement light mode ('colorVuWhiteLight', 'irLight', 'close') without forcing night mode."""
        if not self.cfg.get("has_supplement_light"):
            return {"ok": False, "error": "Supplement light not supported on this camera"}
        if mode not in ("colorVuWhiteLight", "irLight", "close"):
            return {"ok": False, "error": f"Invalid supplementLightMode: {mode}"}
        wb = max(0, min(100, int(white_brightness)))
        ib = max(0, min(100, int(ir_brightness)))
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<SupplementLight version="2.0" xmlns="http://www.std-cgi.com/ver20/XMLSchema">'
            f"<supplementLightMode>{mode}</supplementLightMode>"
            "<mixedLightBrightnessRegulatMode>manual</mixedLightBrightnessRegulatMode>"
            f"<whiteLightBrightness>{wb}</whiteLightBrightness>"
            f"<irLightBrightness>{ib}</irLightBrightness>"
            "</SupplementLight>"
        )
        code, txt = self.isapi_request("PUT", "/ISAPI/Image/channels/1/supplementLight", xml)
        return {"ok": code == 200, "code": code, "state": self.get_supplement_light(), "error": "" if code == 200 else txt[:250]}

    def set_ptz_aux_light(self, on: bool, aux_id: int = 1) -> dict:
        """Control PTZ auxiliary light via official ISAPI /ISAPI/PTZCtrl/channels/1/auxcontrols/{aux_id}."""
        status = "on" if on else "off"
        xml = (
            "<?xml version='1.0' encoding='UTF-8'?>"
            f"<PTZAux><id>{int(aux_id)}</id><type>LIGHT</type><status>{status}</status></PTZAux>"
        )
        code, txt = self.isapi_request("PUT", f"/ISAPI/PTZCtrl/channels/1/auxcontrols/{int(aux_id)}", xml)
        if code == 200:
            self.ptz_aux_states[int(aux_id)] = bool(on)
        return {"ok": code == 200, "code": code, "aux_id": int(aux_id), "on": bool(on), "error": "" if code == 200 else txt[:250]}

    def get_laser_light(self) -> dict:
        """Read LaserLight brightnessLevel on .68."""
        if not self.cfg.get("has_supplement_light"):
            return {"supported": False}
        code, txt = self.isapi_request("GET", "/ISAPI/Image/channels/1/laserLight")
        if code != 200:
            return {"supported": False}
        m_lvl = re.search(r"<brightnessLevel>(\d+)</brightnessLevel>", txt)
        m_mode = re.search(r"<mode>(.*?)</mode>", txt)
        return {
            "supported": True,
            "mode": m_mode.group(1).strip() if m_mode else "manual",
            "brightness": int(m_lvl.group(1)) if m_lvl else 0,
        }

    def set_laser_light(self, brightness: int) -> dict:
        """Set LaserLight brightnessLevel (0..100) on .68 without altering day/night filter."""
        lvl = max(0, min(100, int(brightness)))
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<LaserLight version="2.0" xmlns="http://www.std-cgi.com/ver20/XMLSchema">'
            f"<mode>manual</mode><brightnessLevel>{lvl}</brightnessLevel><laserangle>0</laserangle>"
            "</LaserLight>"
        )
        code, txt = self.isapi_request("PUT", "/ISAPI/Image/channels/1/laserLight", xml)
        return {"ok": code == 200, "code": code, "brightness": lvl, "error": "" if code == 200 else txt[:250]}

    def set_ircut_filter(self, mode: str) -> dict:
        """Set ONVIF Imaging IrCutFilter ('ON', 'OFF', 'AUTO')."""
        img_url = self._svc("ver20/imaging/wsdl", "/onvif/Imaging")
        m = mode.upper()
        if m not in ("ON", "OFF", "AUTO"):
            return {"ok": False, "error": f"Invalid IrCutFilter mode: {mode}"}
        body = (
            '<SetImagingSettings xmlns="http://www.onvif.org/ver20/imaging/wsdl">'
            f"<VideoSourceToken>{html.escape(self.video_source_token)}</VideoSourceToken>"
            f'<ImagingSettings><IrCutFilter xmlns="http://www.onvif.org/ver10/schema">{m}</IrCutFilter></ImagingSettings>'
            "</SetImagingSettings>"
        )
        code, txt = self.soap_call(img_url, body)
        return {"ok": code == 200, "code": code, "error": "" if code == 200 else txt[:250]}

    def get_relay_status(self) -> list[dict]:
        """Read IO output / relay states."""
        code, txt = self.isapi_request("GET", "/ISAPI/System/IO/outputs")
        if code != 200:
            return []
        root = ET.fromstring(txt)
        res = []
        for port in root.iter():
            if port.tag.endswith("IOOutputPort"):
                pid = ""
                for c in port:
                    if c.tag.endswith("id") and c.text:
                        pid = c.text.strip()
                st_code, st_txt = self.isapi_request("GET", f"/ISAPI/System/IO/outputs/{pid}/status")
                state = "inactive"
                if st_code == 200:
                    m = re.search(r"<ioState>(.*?)</ioState>", st_txt)
                    if m:
                        state = m.group(1).strip()
                res.append({"id": pid, "token": f"AlarmOut_{pid}", "state": state})
        return res

    def set_relay_state(self, relay_id: str, active: bool) -> dict:
        """Set relay output via ONVIF SetRelayOutputState (with ISAPI IO trigger fallback)."""
        token = relay_id if str(relay_id).startswith("AlarmOut_") else f"AlarmOut_{relay_id}"
        num_id = token.replace("AlarmOut_", "")
        io_url = self._svc("deviceIO/wsdl", "/onvif/DeviceIO")
        logical = "active" if active else "inactive"
        body = (
            '<SetRelayOutputState xmlns="http://www.onvif.org/ver10/deviceIO/wsdl">'
            f"<RelayOutputToken>{html.escape(token)}</RelayOutputToken>"
            f"<LogicalState>{logical}</LogicalState>"
            "</SetRelayOutputState>"
        )
        code, txt = self.soap_call(io_url, body)
        if code == 200:
            return {"ok": True, "via": "onvif", "token": token, "active": active}
        # ISAPI fallback
        xml = f'<?xml version="1.0" encoding="UTF-8"?><IOPortData version="2.0" xmlns="http://www.std-cgi.com/ver20/XMLSchema"><outputState>{"high" if active else "low"}</outputState></IOPortData>'
        c2, t2 = self.isapi_request("PUT", f"/ISAPI/System/IO/outputs/{num_id}/trigger", xml)
        return {"ok": c2 == 200, "via": "isapi", "token": token, "active": active, "error": "" if c2 == 200 else t2[:250]}

    def get_audio_config(self) -> dict:
        """Read TwoWayAudio channel 1 parameters (visible camera .68)."""
        if not self.cfg.get("has_audio"):
            return {"supported": False}
        code, txt = self.isapi_request("GET", "/ISAPI/System/TwoWayAudio/channels/1")
        if code != 200:
            return {"supported": True, "ok": False, "error": f"HTTP {code}"}
        root = ET.fromstring(txt)
        def _val(tag: str, default: str = "") -> str:
            for el in root.iter():
                if el.tag.endswith(tag) and el.text is not None:
                    return el.text.strip()
            return default
        return {
            "supported": True,
            "ok": True,
            "enabled": _val("enabled", "false") == "true",
            "codec": _val("audioCompressionType", "G.711alaw"),
            "speaker_volume": int(_val("speakerVolume", "50")),
            "mic_volume": int(_val("microphoneVolume", "100")),
            "noise_reduce": _val("noisereduce", "false") == "true",
        }

    def set_audio_config(
        self, speaker_volume: int | None = None, mic_volume: int | None = None, noise_reduce: bool | None = None, enabled: bool = True
    ) -> dict:
        """Update TwoWayAudio channel 1 parameters on .68."""
        cur = self.get_audio_config()
        if not cur.get("supported"):
            return {"ok": False, "error": "Audio not supported"}
        sp = max(0, min(100, int(speaker_volume if speaker_volume is not None else cur.get("speaker_volume", 50))))
        mc = max(0, min(100, int(mic_volume if mic_volume is not None else cur.get("mic_volume", 100))))
        nr = bool(noise_reduce if noise_reduce is not None else cur.get("noise_reduce", False))
        codec = cur.get("codec", "G.711alaw")
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<TwoWayAudioChannel version="2.0" xmlns="http://www.std-cgi.com/ver20/XMLSchema">'
            "<id>1</id>"
            f"<enabled>{'true' if enabled else 'false'}</enabled>"
            f"<audioCompressionType>{html.escape(codec)}</audioCompressionType>"
            f"<speakerVolume>{sp}</speakerVolume>"
            f"<microphoneVolume>{mc}</microphoneVolume>"
            f"<noisereduce>{'true' if nr else 'false'}</noisereduce>"
            "<audioInputType>MicIn</audioInputType>"
            "<audioOutputType>Speaker</audioOutputType>"
            "<matrixPickUp>false</matrixPickUp>"
            "</TwoWayAudioChannel>"
        )
        code, txt = self.isapi_request("PUT", "/ISAPI/System/TwoWayAudio/channels/1", xml)
        return {"ok": code == 200, "code": code, "config": self.get_audio_config(), "error": "" if code == 200 else txt[:250]}

    def status_dict(self) -> dict:
        return {
            "key": self.key,
            "name": self.cfg["name"],
            "ip": self.ip,
            "online": self.online,
            "onvif_ok": self.onvif_ok,
            "last_error": self.last_error,
            "time_offset_sec": round(self.time_offset, 1),
            "device_info": self.device_info,
            "profiles": self.profiles,
            "rtsp_uris": {
                "main": self.get_rtsp_url("main", with_credentials=False),
                "sub": self.get_rtsp_url("sub", with_credentials=False),
            },
            "capabilities": {
                "pan_tilt": bool(self.cfg.get("has_pan_tilt")),
                "zoom": bool(self.cfg.get("has_zoom")),
                "supplement_light": bool(self.cfg.get("has_supplement_light")),
                "audio": bool(self.cfg.get("has_audio")),
                "relays": self.relay_tokens,
            },
        }


class DualPtzController:
    """Coordinates ONVIF PTZ, lights, presets, and audio across both cameras."""

    def __init__(self):
        self.cameras: dict[str, OnvifCamera] = {
            key: OnvifCamera(key, cfg) for key, cfg in config.CAMERAS.items()
        }

    def initialize_all(self) -> dict[str, dict]:
        return {key: cam.initialize() for key, cam in self.cameras.items()}

    def get(self, key: str) -> OnvifCamera:
        if key not in self.cameras:
            raise KeyError(f"Unknown camera: {key}")
        return self.cameras[key]

    def ptz_move(self, target: str = "auto", pan: float = 0.0, tilt: float = 0.0, zoom: float = 0.0) -> dict:
        """Route PTZ ContinuousMove: 'auto' sends Pan/Tilt to .64 and Zoom to .68."""
        results = []
        if target == "auto":
            if pan or tilt:
                results.append(self.cameras["thermal"].continuous_move(pan=pan, tilt=tilt, zoom=0.0))
            if zoom:
                results.append(self.cameras["visible"].continuous_move(pan=0.0, tilt=0.0, zoom=zoom))
            if not results:
                return self.ptz_stop("auto")
        else:
            cam = self.get(target)
            results.append(cam.continuous_move(pan=pan, tilt=tilt, zoom=zoom))
        ok = all(r.get("ok") for r in results)
        return {"ok": ok, "results": results}

    def ptz_stop(self, target: str = "auto") -> dict:
        if target == "auto":
            r1 = self.cameras["thermal"].stop(pan_tilt=True, zoom=True)
            r2 = self.cameras["visible"].stop(pan_tilt=False, zoom=True)
            return {"ok": r1.get("ok") and r2.get("ok"), "results": [r1, r2]}
        return self.get(target).stop(pan_tilt=True, zoom=True)

    def light_status(self) -> dict:
        vis = self.cameras["visible"]
        return {
            "visible": vis.get_supplement_light(),
            "light_on": bool(vis.ptz_aux_states.get(1, False)),
        }

    def set_light(
        self,
        action: str | None = None,
        mode: str | None = None,
        white_brightness: int = 60,
        ir_brightness: int = 60,
        relay_id: str | None = None,
        relay_active: bool | None = None,
        ircut_mode: str | None = None,
        channel: str | None = None,
        enabled: bool | None = None,
        brightness: int | None = None,
    ) -> dict:
        results = {}
        lvl = int(brightness if brightness is not None else white_brightness)
        vis = self.cameras["visible"]

        if action in ("on", "all_on") or mode == "colorVuWhiteLight":
            # 1) Configure white supplement light mode + brightness first
            results["visible"] = vis.set_supplement_light("colorVuWhiteLight", lvl, lvl, force_night=False)
            time.sleep(0.15)
            # 2) Trigger the PTZ lightbulb switch (auxcontrols/1) to physically light the LEDs
            results["aux"] = vis.set_ptz_aux_light(True, 1)
        elif action in ("off", "all_off") or mode == "close":
            results["aux"] = vis.set_ptz_aux_light(False, 1)
            results["visible"] = vis.set_supplement_light("close", lvl, lvl, force_night=False)
        elif mode is not None:
            results["visible"] = vis.set_supplement_light(mode, white_brightness, ir_brightness, force_night=False)

        return {"ok": all(v.get("ok", True) for v in results.values()), "results": results, "status": self.light_status()}
