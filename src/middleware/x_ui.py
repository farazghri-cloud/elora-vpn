import json
from typing import Optional
from urllib.parse import quote

import requests
import urllib3

from src import config
from src.hosts.schemas import HostResponse, HostType
from src.logger import logger

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


class XUI:
    def __init__(self, host: HostResponse):
        if host.type is HostType.x_ui_sanaei:
            self.api = MHSANAEI(host=host)
        elif host.type is HostType.x_ui_kafka:
            self.api = FRANZKAFKAYU(host=host)


class MHSANAEI:
    """
    Compatible client for MHSanaei 3x-ui panels.
    Automatically detects and supports both:
      - 3x-ui v3.x (including v3.13.x: CSRF tokens, Bearer API tokens, /clients/* routes, object settings)
      - 3x-ui v2.x (legacy /inbounds/addClient, updateClient, delClient, getClientTraffics, string settings)
    """

    def __init__(self, host: HostResponse):
        logger.debug("Init Sanaei X-UI")
        self._host: HostResponse = host
        self._session = requests.Session()
        self._session.verify = False
        self._csrf_token: Optional[str] = None
        self._api_token: Optional[str] = None
        self._is_v3: bool = False

        self._base_api_url = self._generate_base_url(
            api_path=host.api_path or "/panel/api", ssl=self._host.master
        )
        self._base_root_url = self._derive_root_url(self._base_api_url)
        self._authenticate()
        self._login_cookies = self._session.cookies

    @property
    def api_version_label(self) -> str:
        return "3x-ui v3" if self._is_v3 else "3x-ui v2"

    def _generate_base_url(self, ssl: bool = False, api_path: str = "") -> str:
        address = self._host.domain if self._host.domain else self._host.ip
        clean_path = (api_path or "/panel/api").strip().rstrip("/")
        if clean_path and not clean_path.startswith("/"):
            clean_path = "/" + clean_path

        base_url = "%s://%s:%s%s" % (
            "https" if ssl else "http",
            address,
            self._host.port,
            clean_path,
        )
        logger.debug(f"Base URL is: {base_url}")
        return base_url

    @staticmethod
    def _derive_root_url(base_api_url: str) -> str:
        for suffix in ("/panel/api", "/xui/api", "/api"):
            if base_api_url.endswith(suffix):
                return base_api_url[: -len(suffix)]
        return base_api_url

    def _refresh_csrf_token(self) -> bool:
        """Fetch CSRF token from 3x-ui v3 (/csrf-token). Returns True if v3 endpoint exists."""
        csrf_url = f"{self._base_root_url}/csrf-token"
        try:
            resp = self._session.get(
                csrf_url,
                verify=False,
                timeout=config.X_UI_REQUEST_TIMEOUT,
            )
            if resp.status_code == 200:
                data = resp.json()
                token = data.get("obj") if isinstance(data, dict) else None
                if data.get("success") is True and token:
                    self._csrf_token = str(token)
                    self._is_v3 = True
                    return True
        except Exception as e:
            logger.debug(f"CSRF probe note for {csrf_url}: {e}")
        return False

    def _authenticate(self):
        username = (self._host.username or "").strip()
        password = (self._host.password or "").strip()

        # Support 3x-ui v3 API Token (set username to 'token'/'bearer' or prefix password with 'Bearer ')
        if username.lower() in ("token", "bearer", "api_token") or password.lower().startswith("bearer "):
            raw_token = password[7:].strip() if password.lower().startswith("bearer ") else password
            if not raw_token:
                raise RuntimeError("Empty 3x-ui API token")
            self._api_token = raw_token
            self._is_v3 = True
            self._session.headers.update({"Authorization": f"Bearer {raw_token}"})

            probe = self._session.get(
                f"{self._base_api_url}/inbounds/list",
                verify=False,
                timeout=config.X_UI_REQUEST_TIMEOUT,
            )
            if probe.status_code != 200:
                raise RuntimeError(
                    f"3x-ui Bearer token auth failed (HTTP {probe.status_code})"
                )
            return

        # Standard username/password login (auto-detects v3 CSRF vs v2 legacy)
        self._refresh_csrf_token()

        login_url = f"{self._base_root_url}/login"
        payload = {"username": username, "password": password}
        headers = {}
        if self._csrf_token:
            headers["X-CSRF-Token"] = self._csrf_token

        logger.debug(f"Try login with url: {login_url} (v3={self._is_v3})")
        req = self._session.post(
            login_url,
            data=payload,
            headers=headers,
            verify=False,
            timeout=config.X_UI_REQUEST_TIMEOUT,
        )
        logger.debug(f"Login response ({req.status_code}): {req.text[:300]}")

        if req.status_code >= 400:
            raise RuntimeError(f"3x-ui login failed with HTTP {req.status_code}")

        try:
            body = req.json()
            if isinstance(body, dict) and body.get("success") is False:
                raise RuntimeError(
                    f"3x-ui login rejected: {body.get('msg') or 'invalid credentials'}"
                )
        except ValueError:
            pass

        # Refresh CSRF token after login in case v3 rotated the session
        if self._is_v3:
            self._refresh_csrf_token()

    def _request(self, method: str, url: str, retry_csrf: bool = True, **kwargs):
        headers = dict(kwargs.pop("headers", None) or {})
        method_upper = method.upper()
        if (
            method_upper not in ("GET", "HEAD", "OPTIONS")
            and self._csrf_token
            and not self._api_token
        ):
            headers.setdefault("X-CSRF-Token", self._csrf_token)

        resp = self._session.request(
            method_upper,
            url,
            headers=headers,
            verify=False,
            timeout=config.X_UI_REQUEST_TIMEOUT,
            **kwargs,
        )

        # If a v3 CSRF token rotated/expired, refresh once and retry
        if (
            resp.status_code == 403
            and retry_csrf
            and self._is_v3
            and not self._api_token
            and method_upper not in ("GET", "HEAD", "OPTIONS")
        ):
            if self._refresh_csrf_token() and self._csrf_token:
                headers["X-CSRF-Token"] = self._csrf_token
                resp = self._session.request(
                    method_upper,
                    url,
                    headers=headers,
                    verify=False,
                    timeout=config.X_UI_REQUEST_TIMEOUT,
                    **kwargs,
                )

        return resp

    @staticmethod
    def _is_success_response(resp) -> bool:
        if resp.status_code != 200:
            return False
        try:
            data = resp.json()
            return isinstance(data, dict) and data.get("success") is True
        except Exception:
            return False

    @staticmethod
    def get_account_email_prefix(inbound_key: int, email: str):
        return "%s_%s" % (inbound_key, email)

    @staticmethod
    def get_account_real_email(client_email: str):
        if client_email is None:
            return None

        email_split = client_email.split("_")

        if len(email_split) > 1:
            if client_email.find(config.TEST_ACCOUNT_EMAIL_PREFIX) > 0:
                return config.TEST_ACCOUNT_EMAIL_PREFIX + email_split[-1]
            else:
                return email_split[-1]
        else:
            return None

    def get_client_stat(self, email: str):
        quoted_email = quote(email, safe="")
        v3_url = f"{self._base_api_url}/clients/traffic/{quoted_email}"
        v2_url = f"{self._base_api_url}/inbounds/getClientTraffics/{quoted_email}"
        urls = [v3_url, v2_url] if self._is_v3 else [v2_url, v3_url]

        for url in urls:
            try:
                client_stat = self._request("GET", url)
                logger.debug(
                    f"Status code: {client_stat.status_code} for client {email} ({url})"
                )
                if client_stat.status_code == 404:
                    continue
                if client_stat.status_code != 200:
                    logger.info("Error in fetch api")
                    return None
                data = client_stat.json()
                if url == v3_url:
                    self._is_v3 = True
                obj = data.get("obj") if isinstance(data, dict) else None
                if obj is None:
                    logger.info(f"Account does not exist with email {email}")
                    return None
                return obj
            except Exception as error:
                logger.warning(error)
                return None
        return None

    def reset_client_traffic(self, inbound_id: int, email: str):
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        quoted_email = quote(email, safe="")
        v3_url = f"{self._base_api_url}/clients/resetTraffic/{quoted_email}"
        v2_url = f"{self._base_api_url}/inbounds/{inbound_id}/resetClientTraffic/{quoted_email}"
        urls = [v3_url, v2_url] if self._is_v3 else [v2_url, v3_url]

        for url in urls:
            try:
                response = self._request("POST", url, headers=headers)
                if response.status_code == 404:
                    continue
                if self._is_success_response(response):
                    if url == v3_url:
                        self._is_v3 = True
                    return True
                return False
            except Exception as error:
                logger.warning(error)
                return False
        return False

    def reset_clients_traffic(self, inbound_id: int):
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        v3_url = f"{self._base_api_url}/inbounds/{inbound_id}/resetTraffic"
        v2_url = f"{self._base_api_url}/inbounds/resetAllClientTraffics/{inbound_id}"
        urls = [v3_url, v2_url] if self._is_v3 else [v2_url, v3_url]

        for url in urls:
            try:
                response = self._request("POST", url, headers=headers)
                if response.status_code == 404:
                    continue
                if self._is_success_response(response):
                    if url == v3_url:
                        self._is_v3 = True
                    return True
                return False
            except Exception as error:
                logger.warning(error)
                return False
        return False

    def _resolve_email_by_uuid(self, inbound_id: int, uuid: str) -> Optional[str]:
        clients = self.get_inbound_clients(inbound_id)
        if not clients:
            return None
        for client in clients:
            if client.get("id") == uuid or client.get("password") == uuid:
                return client.get("email")
        return None

    def delete_client(
        self,
        inbound_id: int,
        uuid: str,
        email: Optional[str] = None,
    ):
        headers = {"Content-Type": "application/json", "Accept": "application/json"}

        def _try_v3() -> Optional[bool]:
            target_email = email or self._resolve_email_by_uuid(inbound_id, uuid)
            if not target_email:
                return False
            quoted_email = quote(target_email, safe="")
            url = f"{self._base_api_url}/clients/del/{quoted_email}"
            resp = self._request("POST", url, headers=headers)
            if resp.status_code == 404:
                return None
            return self._is_success_response(resp)

        def _try_v2() -> Optional[bool]:
            url = f"{self._base_api_url}/inbounds/{inbound_id}/delClient/{quote(uuid, safe='')}"
            resp = self._request("POST", url, headers=headers)
            if resp.status_code == 404:
                return None
            return self._is_success_response(resp)

        try:
            attempts = (_try_v3, _try_v2) if self._is_v3 else (_try_v2, _try_v3)
            for fn in attempts:
                res = fn()
                if res is not None:
                    return res
            return False
        except Exception as error:
            logger.warning(error)
            return False

    def add_client(
        self,
        inbound_id: int,
        email: str,
        uuid: str,
        data_limit: int = 0,
        expire_time: int = 0,
        ip_limit: int = 0,
        flow: str = "",
        enable: bool = True,
        inbound_type: str = "",
    ):
        headers = {"Content-Type": "application/json", "Accept": "application/json"}

        def _try_v3() -> Optional[bool]:
            url = f"{self._base_api_url}/clients/add"
            payload = MHSANAEI.get_v3_client_create_payload(
                data_limit=data_limit,
                email=email,
                enable=enable,
                expire_time=expire_time,
                inbound_id=inbound_id,
                uuid=uuid,
                ip_limit=ip_limit,
                flow=flow,
                inbound_type=inbound_type,
            )
            resp = self._request("POST", url, data=payload, headers=headers)
            if resp.status_code == 404:
                return None
            if self._is_success_response(resp):
                self._is_v3 = True
                return True
            logger.warning(
                f"3x-ui v3 add_client failed ({resp.status_code}): {resp.text[:300]}"
            )
            return False

        def _try_v2() -> Optional[bool]:
            url = f"{self._base_api_url}/inbounds/addClient"
            payload = MHSANAEI.get_client_payload(
                data_limit,
                email,
                enable,
                expire_time,
                inbound_id,
                uuid,
                ip_limit=ip_limit,
                flow=flow,
                inbound_type=inbound_type,
            )
            resp = self._request("POST", url, data=payload, headers=headers)
            if resp.status_code == 404:
                return None
            return self._is_success_response(resp)

        try:
            attempts = (_try_v3, _try_v2) if self._is_v3 else (_try_v2, _try_v3)
            for fn in attempts:
                res = fn()
                if res is not None:
                    return res
            return False
        except Exception as error:
            logger.warning(error)
            return False

    def update_client(
        self,
        inbound_id: int,
        email: str,
        uuid: str,
        data_limit: int = 0,
        ip_limit: int = 0,
        flow: str = "",
        expire_time: int = 0,
        enable: bool = True,
        inbound_type: str = "",
    ):
        headers = {"Content-Type": "application/json", "Accept": "application/json"}

        def _try_v3() -> Optional[bool]:
            quoted_email = quote(email, safe="")
            url = f"{self._base_api_url}/clients/update/{quoted_email}?inboundIds={inbound_id}"
            payload = MHSANAEI.get_v3_client_update_payload(
                data_limit=data_limit,
                email=email,
                enable=enable,
                expire_time=expire_time,
                uuid=uuid,
                ip_limit=ip_limit,
                flow=flow,
                inbound_type=inbound_type,
            )
            resp = self._request("POST", url, data=payload, headers=headers)
            if resp.status_code == 404:
                return None
            if self._is_success_response(resp):
                self._is_v3 = True
                return True
            logger.warning(
                f"3x-ui v3 update_client failed ({resp.status_code}): {resp.text[:300]}"
            )
            return False

        def _try_v2() -> Optional[bool]:
            url = f"{self._base_api_url}/inbounds/updateClient/{quote(uuid, safe='')}"
            payload = MHSANAEI.get_client_payload(
                data_limit,
                email,
                enable,
                expire_time,
                inbound_id,
                uuid,
                ip_limit=ip_limit,
                flow=flow,
                inbound_type=inbound_type,
            )
            resp = self._request("POST", url, data=payload, headers=headers)
            if resp.status_code == 404:
                return None
            return self._is_success_response(resp)

        try:
            attempts = (_try_v3, _try_v2) if self._is_v3 else (_try_v2, _try_v3)
            for fn in attempts:
                res = fn()
                if res is not None:
                    return res
            return False
        except Exception as error:
            logger.warning(error)
            return False

    @staticmethod
    def _normalize_protocol_and_flow(flow, inbound_type):
        flow_val = flow.value if hasattr(flow, "value") else (flow or "")
        protocol = (
            inbound_type.value
            if hasattr(inbound_type, "value")
            else str(inbound_type or "")
        ).lower()
        return protocol, flow_val

    @staticmethod
    def get_v3_client_create_payload(
        data_limit: int,
        email: str,
        enable: bool,
        expire_time: int,
        inbound_id: int,
        uuid: str,
        ip_limit: int = 0,
        flow: str = "",
        inbound_type: str = "",
    ) -> str:
        """Build JSON body for 3x-ui v3 POST /panel/api/clients/add (ClientCreatePayload)."""
        protocol, flow_val = MHSANAEI._normalize_protocol_and_flow(flow, inbound_type)

        client = {
            "id": uuid,
            "email": email,
            "limitIp": int(ip_limit or 0),
            "totalGB": int(data_limit or 0),
            "expiryTime": int(expire_time or 0),
            "enable": bool(enable),
            "tgId": 0,
            "subId": "",
        }
        if protocol == "vmess":
            client["security"] = "auto"
        elif protocol == "trojan":
            client["password"] = uuid
        else:
            client["flow"] = flow_val

        return json.dumps({"client": client, "inboundIds": [int(inbound_id)]})

    @staticmethod
    def get_v3_client_update_payload(
        data_limit: int,
        email: str,
        enable: bool,
        expire_time: int,
        uuid: str,
        ip_limit: int = 0,
        flow: str = "",
        inbound_type: str = "",
    ) -> str:
        """Build JSON body for 3x-ui v3 POST /panel/api/clients/update/:email (UpdateByEmailJSON)."""
        protocol, flow_val = MHSANAEI._normalize_protocol_and_flow(flow, inbound_type)

        client = {
            "id": uuid,
            "email": email,
            "limitIp": int(ip_limit or 0),
            "totalGB": int(data_limit or 0),
            "expiryTime": int(expire_time or 0),
            "enable": bool(enable),
        }
        if protocol == "vmess":
            client["security"] = "auto"
        elif protocol == "trojan":
            client["password"] = uuid
        elif flow_val:
            client["flow"] = flow_val

        return json.dumps(client)

    @staticmethod
    def get_client_payload(
        data_limit: int,
        email: str,
        enable: bool,
        expire_time: int,
        inbound_id: int,
        uuid: str,
        ip_limit: int = 0,
        flow: str = "",
        inbound_type: str = "",
    ) -> str:
        """Build JSON body for legacy 3x-ui v2 POST /panel/api/inbounds/addClient & updateClient."""
        protocol, flow_val = MHSANAEI._normalize_protocol_and_flow(flow, inbound_type)

        if protocol == "vmess":
            client = {
                "id": uuid,
                "security": "auto",
                "alterId": 0,
                "email": email,
                "limitIp": ip_limit,
                "totalGB": data_limit,
                "expiryTime": expire_time,
                "enable": enable,
                "tgId": "",
                "subId": "",
            }
        else:
            client = {
                "id": uuid,
                "flow": flow_val,
                "alterId": 0,
                "email": email,
                "limitIp": ip_limit,
                "totalGB": data_limit,
                "expiryTime": expire_time,
                "enable": enable,
                "tgId": "",
                "subId": "",
            }
        clients_object = {"clients": [client]}
        return json.dumps(
            {"id": inbound_id, "settings": json.dumps(clients_object)}
        )

    def get_inbound_client_stats(self, inbound_id: int):
        try:
            logger.debug(f"Get clients from {self._host.name} inbound {inbound_id}")
            url = f"{self._base_api_url}/inbounds/list"
            response = self._request("GET", url)
            if response.status_code != 200:
                return None
            data = response.json()
            remote_inbound_list = data.get("obj") if isinstance(data, dict) else None
            if remote_inbound_list is not None:
                for remote_inbound in remote_inbound_list:
                    if int(remote_inbound["id"]) == int(inbound_id):
                        return remote_inbound.get("clientStats") or []
            return None
        except Exception as error:
            logger.warning(error)
            return None

    def remove_inbound_clients(self, inbound_id: int):
        remote_inbound_clients = self.get_inbound_clients(inbound_id)
        if not remote_inbound_clients:
            return

        for client in remote_inbound_clients:
            client_email = client.get("email")
            uuid = client.get("id") or client.get("password") or ""
            enable = client.get("enable")
            logger.info(
                f"Try to delete Email: {client_email}, UUID: {uuid}, Enable:{enable}"
            )
            account_email = self.get_account_real_email(client_email)

            if account_email is None:
                logger.warning("This client is not handle with Elora Panel! Skip!")
                continue

            deleted = self.delete_client(
                inbound_id=inbound_id, uuid=uuid, email=client_email
            )
            if not deleted:
                logger.error(
                    f"Error in delete account email {client_email} in this inbound!"
                )
            else:
                logger.info(
                    f"Client email {client_email} Successfully deleted in this inbound!"
                )

    def get_inbound_clients(self, inbound_id: int):
        try:
            logger.info(f"Get clients from {self._host.name} inbound {inbound_id}")
            url = f"{self._base_api_url}/inbounds/get/{inbound_id}"
            inbound_stat = self._request("GET", url)
            logger.debug(
                f"Status code: {inbound_stat.status_code} for Inbound {inbound_id}"
            )
            if inbound_stat.status_code != 200:
                return None

            data = inbound_stat.json()
            obj = data.get("obj") if isinstance(data, dict) else None
            if not isinstance(obj, dict):
                return None

            settings = obj.get("settings")
            if isinstance(settings, dict):
                # 3x-ui v3 emits settings as a nested JSON object
                self._is_v3 = True
                setting_obj = settings
            elif isinstance(settings, str) and settings.strip():
                # 3x-ui v2 emits settings as an escaped JSON string
                setting_obj = json.loads(settings)
            else:
                return []

            clients = setting_obj.get("clients")
            return clients if isinstance(clients, list) else []
        except Exception as error:
            logger.warning(error)
            return None


class FRANZKAFKAYU:
    def __init__(self):
        logger.info("init Kafka")

    def reset_traffic(self):
        logger.info(f"Traffic reseted {self.__class__}")
