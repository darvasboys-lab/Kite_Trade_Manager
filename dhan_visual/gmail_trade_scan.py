"""Local read-only Gmail integration; never sends, deletes or marks mail read."""
import base64
import hashlib
import json
import os
import secrets
import time
from datetime import datetime, timezone
from email.utils import parseaddr
from pathlib import Path
from threading import RLock
from urllib.parse import urlencode, quote
import requests
from cryptography.fernet import Fernet, InvalidToken
from .mobile_fyers_vault import _key, _locked, _read, _write

SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
REDIRECT = "http://127.0.0.1:8502/"
AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com/token"
API = "https://gmail.googleapis.com/gmail/v1/users/me"
HEADER = b"CCSGM1:"
LOCK = RLock()
PENDING = {}
TTL = 600


class GmailError(ValueError):
    pass


def location():
    return Path.home() / ".ccs-private" / "gmail.vault"


def client_config(raw):
    try:
        config = json.loads(raw)["web"]
        client, secret = config["client_id"], config["client_secret"]
        if (not isinstance(client,str) or not client.endswith(".apps.googleusercontent.com")
                or not isinstance(secret,str) or not 8 <= len(secret) <= 256
                or REDIRECT not in config["redirect_uris"]):
            raise ValueError()
        return {"client_id":client,"client_secret":secret}
    except (ValueError, TypeError, KeyError):
        raise GmailError("Use a Google Web application OAuth JSON with the exact CCS redirect URI.") from None


class Vault:
    def __init__(self,path,salt,cipher,raw,data):
        self.path,self.salt,self.cipher,self.raw,self.data=path,salt,cipher,raw,data

    @classmethod
    def create(cls, password, config, path=None):
        path=Path(path) if path is not None else location()
        salt=os.urandom(16)
        cipher=Fernet(_key(password,salt))
        data={"client":config,"version":1}
        raw=HEADER+salt+cipher.encrypt(json.dumps(data).encode())
        with _locked(path):
            if os.path.lexists(path):
                raise GmailError("Gmail vault already exists; unlock it instead.")
            _write(path,raw)
        return cls(path,salt,cipher,raw,data)

    @classmethod
    def unlock(cls,password,path=None):
        path=Path(path) if path is not None else location()
        with _locked(path):
            raw=_read(path)
        try:
            if not raw.startswith(HEADER):
                raise ValueError()
            salt=raw[len(HEADER):len(HEADER)+16]
            cipher=Fernet(_key(password,salt))
            data=json.loads(cipher.decrypt(raw[len(HEADER)+16:]))
            if data["version"]!=1:
                raise ValueError()
        except (InvalidToken,ValueError,TypeError,KeyError):
            raise GmailError("Wrong passphrase or damaged Gmail vault.") from None
        return cls(path,salt,cipher,raw,data)

    def replace(self,data):
        raw=HEADER+self.salt+self.cipher.encrypt(json.dumps(data).encode())
        with _locked(self.path):
            if _read(self.path)!=self.raw:
                raise GmailError("Gmail vault changed. Unlock it again.")
            _write(self.path,raw)
        self.raw,self.data=raw,data

    def disconnect(self):
        self.replace({"version":1,"client":self.data["client"]})


def request(method,url,**kwargs):
    try:
        r=requests.request(method,url,timeout=15,allow_redirects=False,**kwargs)
        if r.status_code!=200:
            raise GmailError("Google rejected the request (HTTP %d). Check consent or reconnect."%r.status_code)
        data=r.json()
        if not isinstance(data,dict):
            raise ValueError()
        return data
    except (requests.RequestException,ValueError) as exc:
        if isinstance(exc,GmailError):
            raise
        raise GmailError("Google request failed. Retry when connected.") from None


def prepare(vault):
    with LOCK:
        now=time.monotonic()
        for key,p in list(PENDING.items()):
            if now-p[0]>TTL or p[1] is vault:
                PENDING.pop(key,None)
        if len(PENDING)>=8:
            raise GmailError("Too many pending Gmail authorizations.")
        state="ccs-gmail-"+secrets.token_urlsafe(32)
        verifier=secrets.token_urlsafe(64)
        PENDING[state]=(now,vault,verifier)
    challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return AUTH+"?"+urlencode({"client_id":vault.data["client"]["client_id"],
        "redirect_uri":REDIRECT,"response_type":"code","scope":SCOPE,
        "access_type":"offline","prompt":"consent","state":state,
        "code_challenge":challenge,"code_challenge_method":"S256"})


def cancel(vault):
    with LOCK:
        for key,p in list(PENDING.items()):
            if p[1] is vault:
                PENDING.pop(key,None)


def consume(state,code):
    with LOCK:
        p=PENDING.pop(state,None)
    if not p or time.monotonic()-p[0]>TTL or not code or len(code)>4096:
        raise GmailError("Invalid or expired Gmail authorization. Start again.")
    _,vault,verifier=p
    token=request("POST",TOKEN,data={**vault.data["client"],"code":code,
        "grant_type":"authorization_code","redirect_uri":REDIRECT,"code_verifier":verifier})
    if set(token.get("scope","").split())!={SCOPE} or not token.get("refresh_token") or not token.get("access_token"):
        raise GmailError("Google did not grant the requested read-only offline permission.")
    profile=request("GET",API+"/profile",headers={"Authorization":"Bearer "+token["access_token"]})
    account=profile.get("emailAddress")
    if not isinstance(account,str) or "@" not in account:
        raise GmailError("Unable to verify Gmail account.")
    previous=vault.data
    cutoff=previous.get("cutoff") if previous.get("account")==account else None
    vault.replace({"version":1,"client":previous["client"],"account":account,
                   "refresh_token":token["refresh_token"],"cutoff":cutoff})
    return account


def access_token(vault):
    data=vault.data
    if not data.get("refresh_token"):
        raise GmailError("Connect Gmail first.")
    token=request("POST",TOKEN,data={**data["client"],"refresh_token":data["refresh_token"],
                                   "grant_type":"refresh_token"})
    if not token.get("access_token") or (token.get("scope") and set(token["scope"].split())!={SCOPE}):
        raise GmailError("Gmail access could not be refreshed.")
    return token["access_token"]


def candidate(message,cutoff):
    headers={h["name"].lower():h["value"] for h in message.get("payload",{}).get("headers",[])}
    sender=parseaddr(headers.get("from",""))[1].lower()
    domain=sender.rpartition("@")[2]
    if not any(domain==d or domain.endswith("."+d) for d in ("zerodha.com","kite.trade")):
        return None
    subject=headers.get("subject","")
    if not any(k in subject.lower() for k in ("trade","order","contract note","execution")):
        return None
    stamp=int(message.get("internalDate","0"))//1000
    if stamp<=cutoff:
        return None
    return {"id":message["id"],"date":datetime.fromtimestamp(stamp,timezone.utc).isoformat(),
            "sender":sender,"subject":subject[:300],"preview":message.get("snippet","")[:500],
            "status":"Review required"}


def scan(vault,seen=(),limit=100,checked_ids=None):
    cutoff=vault.data.get("cutoff")
    if type(cutoff) is not int:
        raise GmailError("Confirm manual opening positions and set the scan start first.")
    headers={"Authorization":"Bearer "+access_token(vault)}
    query="{from:zerodha.com from:kite.trade} {subject:trade subject:order subject:contract subject:execution} -in:spam -in:trash after:"+str(cutoff)
    known=set(seen)
    items=[]
    page=None
    checked=0
    while True:
        params={"q":query,"maxResults":100}
        if page:
            params["pageToken"]=page
        result=request("GET",API+"/messages",headers=headers,params=params)
        for item in result.get("messages",[]):
            mid=item["id"]
            if mid in known:
                continue
            if checked>=limit:
                return items,True
            checked+=1
            msg=request("GET",API+"/messages/"+quote(mid,safe=""),headers=headers,
                        params={"format":"metadata","metadataHeaders":["From","Subject"]})
            row=candidate(msg,cutoff)
            if row:
                items.append(row)
            known.add(mid)
            if checked_ids is not None:
                checked_ids.add(mid)
        page=result.get("nextPageToken")
        if not page:
            return items,False


def read_notification(vault,message_id):
    """Read one selected candidate, plain text only; no HTML or attachments."""
    token=access_token(vault)
    message=request("GET",API+"/messages/"+quote(message_id,safe=""),
                    headers={"Authorization":"Bearer "+token},params={"format":"full"})
    if not candidate(message,vault.data["cutoff"]):
        raise GmailError("Message is not an eligible notification.")
    def parts(item):
        if item.get("mimeType")=="text/plain" and not item.get("filename"):
            data=item.get("body",{}).get("data","")
            if isinstance(data,str) and len(data)<=100000:
                try:
                    yield base64.urlsafe_b64decode(data+"="*(-len(data)%4)).decode("utf-8","replace")
                except (ValueError,UnicodeError):
                    pass
        for child in item.get("parts",[]):
            yield from parts(child)
    return ("\n".join(parts(message.get("payload",{}))) or message.get("snippet",""))[:12000]
