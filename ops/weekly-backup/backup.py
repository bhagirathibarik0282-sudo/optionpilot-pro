"""Standalone, opt-in encrypted PostgreSQL backup worker. No DB writes or deletes."""
import hashlib
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlparse, unquote, parse_qs
from urllib.request import Request, urlopen

CHUNK = 8 * 1024 * 1024
API = "https://www.googleapis.com"
TOKEN_URL = "https://oauth2.googleapis.com/token"

def required(name):
    value = os.environ.get(name, "").strip()
    if not value or value.startswith("${{"):
        raise RuntimeError("MISSING_OR_UNRESOLVED_" + name)
    return value

def request(url, method="GET", headers=None, data=None, allow_308=False):
    try:
        return urlopen(Request(url, data=data, headers=headers or {}, method=method), timeout=180)
    except HTTPError as exc:
        if allow_308 and exc.code == 308:
            return exc
        code = exc.code
        exc.close()
        raise RuntimeError("HTTP_" + str(code)) from None

def connected_refresh_token(client_id, client_secret):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    env = database_env(required("DATABASE_URL"))
    env["PGOPTIONS"] = "-c default_transaction_read_only=on -c statement_timeout=10000"
    q = "SELECT payload FROM app_state_log WHERE kind='GOOGLE_DRIVE_CONNECTED_SESSION_V1' ORDER BY payload->>'connectedAt' DESC, id DESC LIMIT 1"
    result = subprocess.run(["psql", "-X", "-A", "-t", "-w", "-v", "ON_ERROR_STOP=1", "-c", q],
                            env=env, capture_output=True, check=True, timeout=30)
    if not result.stdout.strip():
        return required("GOOGLE_REFRESH_TOKEN")
    obj = json.loads(result.stdout)
    if obj.get("version") != "GOOGLE_DRIVE_CONNECTED_SESSION_V1" or obj.get("clientFingerprint") != hashlib.sha256(client_id.encode()).hexdigest():
        raise RuntimeError("CONNECTED_SESSION_CLIENT_MISMATCH")
    parts = obj["refreshTokenEncrypted"].split(":")
    if len(parts) != 3 or not re.fullmatch(r"[0-9a-fA-F]{24}",parts[0]) or not re.fullmatch(r"[0-9a-fA-F]{32}",parts[1]) or not re.fullmatch(r"(?:[0-9a-fA-F]{2})+",parts[2]):
        raise RuntimeError("CONNECTED_SESSION_FORMAT_INVALID")
    iv, tag, ciphertext = map(bytes.fromhex, parts)
    token = AESGCM(hashlib.sha256(client_secret.encode()).digest()).decrypt(iv, ciphertext+tag, None).decode()
    if not token:
        raise RuntimeError("CONNECTED_SESSION_EMPTY")
    return token

def get_token():
    client_id = required("GOOGLE_CLIENT_ID")
    client_secret = required("GOOGLE_CLIENT_SECRET")
    data = urlencode({
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": connected_refresh_token(client_id, client_secret),
        "grant_type": "refresh_token",
    }).encode()
    try:
        with request(TOKEN_URL, "POST", {"Content-Type": "application/x-www-form-urlencoded"}, data) as response:
            return json.load(response)["access_token"]
    except RuntimeError as exc:
        raise RuntimeError("OAUTH_" + str(exc)) from None

def sha256(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()

def validate_session(url):
    u = urlparse(url)
    if u.scheme != "https" or u.hostname != "www.googleapis.com" or u.username or u.password or u.port not in (None,443):
        raise RuntimeError("UNEXPECTED_UPLOAD_ENDPOINT")
    return url

def verify_resume(headers, end):
    match = re.fullmatch(r"bytes=0-(\d+)", headers.get("Range", ""))
    if not match or int(match.group(1)) != end:
        raise RuntimeError("UPLOAD_OFFSET_MISMATCH")

def database_env(database_url):
    u = urlparse(database_url)
    if u.scheme not in ("postgres", "postgresql") or not u.hostname or not u.username or not u.path[1:] or u.password is None or u.fragment:
        raise RuntimeError("INVALID_DATABASE_URL")
    query = parse_qs(u.query, strict_parsing=True)
    if set(query) - {"sslmode"} or any(len(v) != 1 for v in query.values()):
        raise RuntimeError("UNSUPPORTED_DATABASE_URL_OPTIONS")
    sslmode = query.get("sslmode", ["prefer"])[0]
    if sslmode not in ("disable", "allow", "prefer", "require", "verify-ca", "verify-full"):
        raise RuntimeError("INVALID_DATABASE_SSLMODE")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    env.update(PGHOST=u.hostname, PGPORT=str(u.port or 5432), PGUSER=unquote(u.username),
               PGPASSWORD=unquote(u.password), PGDATABASE=unquote(u.path[1:]), PGSSLMODE=sslmode,
               PGCONNECT_TIMEOUT="15")
    return env

def make_dump(path, recipient, database_url):
    if not re.fullmatch(r"age1[0-9a-z]+", recipient):
        raise RuntimeError("INVALID_AGE_RECIPIENT")
    env = database_env(database_url)
    # Keep the URI out of command-line arguments. Never store plaintext dumps on disk.
    with path.open("xb") as target:
        with subprocess.Popen(["pg_dump", "--no-password", "--format=custom", "--lock-wait-timeout=5s"],
                              env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as dump:
            try:
                with subprocess.Popen(["age", "-r", recipient], stdin=dump.stdout,
                                      stdout=target, stderr=subprocess.DEVNULL) as encrypt:
                    dump.stdout.close()
                    encryption_code = encrypt.wait()
                dump_code = dump.wait()
            finally:
                if dump.poll() is None:
                    dump.kill()
                    dump.wait()
    if dump_code or encryption_code or path.stat().st_size == 0:
        raise RuntimeError("DUMP_OR_ENCRYPTION_FAILED")

def upload(path, folder, token, digest):
    size = path.stat().st_size
    auth = {"Authorization": "Bearer " + token}
    meta = json.dumps({"name": path.name, "parents": [folder],
                       "appProperties": {"sha256": digest, "schema": "OPTIONPILOT_FULL_AGE_V1"}}).encode()
    headers = dict(auth, **{"Content-Type": "application/json; charset=UTF-8",
                           "X-Upload-Content-Type": "application/octet-stream",
                           "X-Upload-Content-Length": str(size)})
    url = API + "/upload/drive/v3/files?uploadType=resumable&fields=id,name,size,sha256Checksum,parents,trashed"
    with request(url, "POST", headers, meta) as response:
        session = validate_session(response.headers["Location"])
    uploaded = None
    offset = 0
    with path.open("rb") as f:
        while offset < size:
            data = f.read(CHUNK)
            if not data:
                raise RuntimeError("LOCAL_FILE_TRUNCATED")
            end = offset + len(data) - 1
            headers = dict(auth, **{"Content-Type": "application/octet-stream",
                                    "Content-Length": str(len(data)),
                                    "Content-Range": f"bytes {offset}-{end}/{size}"})
            with request(session, "PUT", headers, data, allow_308=True) as response:
                if response.code == 308:
                    if end == size - 1:
                        raise RuntimeError("UPLOAD_FINAL_RESPONSE_MISSING")
                    verify_resume(response.headers, end)
                else:
                    if end != size - 1 or response.code not in (200, 201):
                        raise RuntimeError("UNEXPECTED_UPLOAD_RESPONSE")
                    uploaded = json.load(response)
            offset = end + 1
    if not uploaded or not uploaded.get("id"):
        raise RuntimeError("UPLOAD_NOT_COMPLETED")
    return uploaded["id"]

def verify(file_id, path, folder, token, digest):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", file_id):
        raise RuntimeError("INVALID_FILE_ID")
    auth = {"Authorization": "Bearer " + token}
    url = API + "/drive/v3/files/" + file_id
    with request(url + "?fields=id,name,size,sha256Checksum,parents,trashed,shared", headers=auth) as response:
        meta = json.load(response)
    size = path.stat().st_size
    if (meta.get("id") != file_id or meta.get("name") != path.name or meta.get("trashed") is not False
        or meta.get("shared") is not False or folder not in meta.get("parents", []) or int(meta.get("size", -1)) != size
        or (meta.get("sha256Checksum") and meta["sha256Checksum"] != digest)):
        raise RuntimeError("DRIVE_METADATA_MISMATCH")
    h = hashlib.sha256()
    count = 0
    with request(url + "?alt=media", headers=auth) as response:
        for block in iter(lambda: response.read(CHUNK), b""):
            h.update(block)
            count += len(block)
    if count != size or h.hexdigest() != digest:
        raise RuntimeError("DRIVE_READBACK_MISMATCH")
    return count

def private_folder(folder, token):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", folder):
        raise RuntimeError("INVALID_FOLDER_ID")
    fields = urlencode({"fields":"id,mimeType,trashed,shared,capabilities(canAddChildren)"})
    try:
        with request(API + "/drive/v3/files/" + folder + "?" + fields,
                     headers={"Authorization":"Bearer " + token}) as response:
            info = json.load(response)
    except RuntimeError as exc:
        raise RuntimeError("FOLDER_" + str(exc)) from None
    if (info.get("id") != folder or info.get("mimeType") != "application/vnd.google-apps.folder"
        or info.get("trashed") is not False or info.get("shared") is not False
        or not info.get("capabilities", {}).get("canAddChildren")):
        raise RuntimeError("BACKUP_FOLDER_NOT_PRIVATE_WRITABLE")
    return folder

def provision_folder(token):
    # Only in explicit PROBE mode. App-created folder works with narrow drive.file scope.
    auth = {"Authorization":"Bearer " + token}
    q = "trashed = false and mimeType = 'application/vnd.google-apps.folder' and appProperties has { key='optionpilotRole' and value='weeklyBackupV1' }"
    params = urlencode({"q":q,"fields":"nextPageToken,files(id)","pageSize":100})
    with request(API + "/drive/v3/files?" + params, headers=auth) as response:
        result = json.load(response)
    files = result.get("files", [])
    if result.get("nextPageToken") or len(files)>1:
        raise RuntimeError("AMBIGUOUS_BACKUP_FOLDERS")
    if files:
        return private_folder(files[0]["id"],token)
    body = json.dumps({"name":"OptionPilot Weekly Encrypted Backups",
                       "mimeType":"application/vnd.google-apps.folder",
                       "appProperties":{"optionpilotRole":"weeklyBackupV1"}}).encode()
    with request(API + "/drive/v3/files?fields=id", "POST",
                 dict(auth, **{"Content-Type":"application/json"}), body) as response:
        folder = json.load(response)["id"]
    return private_folder(folder,token)

def probe(folder, token, recipient):
    with tempfile.TemporaryDirectory(prefix="optionpilot-backup-probe-") as tmp:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        path = Path(tmp) / ("optionpilot-backup-probe-" + stamp + ".age")
        with path.open("xb") as target:
            subprocess.run(["age","-r",recipient], input=b"OptionPilot encrypted cloud backup probe v1",
                           stdout=target, stderr=subprocess.DEVNULL, check=True, timeout=30)
        digest = sha256(path)
        file_id = upload(path,folder,token,digest)
        size = verify(file_id,path,folder,token,digest)
        print(json.dumps({"status":"PROBE_DRIVE_READBACK_VERIFIED","folder_id":folder,
                          "file_id":file_id,"bytes":size,"sha256":digest}),flush=True)

def main():
    if os.environ.get("WEEKLY_BACKUP_ENABLED") != "true":
        raise RuntimeError("BACKUP_NOT_ENABLED")
    recipient = required("BACKUP_AGE_RECIPIENT")
    db = required("DATABASE_URL")
    mode = os.environ.get("BACKUP_MODE","FULL")
    if mode not in ("PROBE","FULL"):
        raise RuntimeError("INVALID_BACKUP_MODE")
    token = get_token()
    if mode == "PROBE":
        # Do not read or export production market data in the preflight.
        folder = provision_folder(token)
        probe(folder,token,recipient)
        return
    # FULL never creates or guesses a folder. Use the independently verified probe folder.
    folder = private_folder(required("GOOGLE_DRIVE_BACKUP_FOLDER_ID"),token)
    with tempfile.TemporaryDirectory(prefix="optionpilot-backup-") as tmp:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        path = Path(tmp) / ("optionpilot-full-" + stamp + ".dump.age")
        make_dump(path, recipient, db)
        digest = sha256(path)
        token = get_token()
        file_id = upload(path, folder, token, digest)
        size = verify(file_id, path, folder, get_token(), digest)
        print(json.dumps({"status": "DRIVE_READBACK_VERIFIED", "file_id": file_id,
                          "bytes": size, "sha256": digest, "restore_tested": False}), flush=True)

if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Never emit OAuth responses, connection strings or arbitrary exception text.
        import sys
        safe = str(exc)
        reason = safe if isinstance(exc, RuntimeError) and re.fullmatch(r"[A-Z0-9_]+", safe) else type(exc).__name__
        print("WEEKLY_BACKUP_FAILED:" + reason, file=sys.stderr, flush=True)
        sys.exit(1)
