# -*- coding: utf-8 -*-
"""ModelGo API client: chat (OpenAI Chat Completions) and images (unified endpoint)."""
import base64
import io

import requests
from PIL import Image

API = "https://api.modelgo.ai/v1"


class ModelGoError(Exception):
    pass


def to_data_uri(path, max_side=2048):
    """Downscale an image file and return it as a JPEG data URI."""
    img = Image.open(path)
    img = img.convert("RGB")
    w, h = img.size
    scale = min(1.0, max_side / max(w, h))
    if scale < 1.0:
        img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


# Pixel sizes kept at or below 2.61MP so Seedream bills as a "small" image.
SEEDREAM_SIZES = {
    "1:1": "1536x1536",
    "3:4": "1344x1792",
    "4:3": "1792x1344",
    "9:16": "1152x2048",
    "16:9": "2048x1152",
}
SEEDREAM_SIZES_4K = {
    "1:1": "4096x4096",
    "3:4": "3072x4096",
    "4:3": "4096x3072",
    "9:16": "2304x4096",
    "16:9": "4096x2304",
}
GPT_IMAGE_SIZES = {
    "1:1": "1024x1024",
    "3:4": "1024x1536",
    "9:16": "1024x1536",
    "4:3": "1536x1024",
    "16:9": "1536x1024",
}


def max_refs(model):
    if model.startswith("gpt-image"):
        return 2
    return 6


class ModelGo:
    def __init__(self, api_key):
        self.s = requests.Session()
        self.s.headers.update({
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
        })

    def _post(self, path, body, timeout):
        r = self.s.post(API + path, json=body, timeout=timeout)
        if r.status_code >= 400:
            raise ModelGoError("HTTP %s: %s" % (r.status_code, r.text[:500]))
        return r.json()

    # ---------- text ----------
    def chat(self, model, messages, tools=None):
        """Returns (message, usage). usage = {"in": n, "out": n, "cached": n}."""
        body = {"model": model, "messages": messages, "max_tokens": 8192}
        if tools:
            body["tools"] = tools
        data = self._post("/chat/completions", body, timeout=300)
        try:
            msg = data["choices"][0]["message"]
        except (KeyError, IndexError):
            raise ModelGoError("返回格式异常: %s" % str(data)[:500])
        u = data.get("usage") or {}
        cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens") or u.get("cache_read_input_tokens") or 0
        usage = {"in": u.get("prompt_tokens", 0) or 0,
                 "out": u.get("completion_tokens", 0) or 0,
                 "cached": cached or 0}
        return msg, usage

    # ---------- images ----------
    def image(self, model, prompt, ref_paths=None, aspect="3:4", res="2K"):
        """Generate one image. Returns raw image bytes."""
        refs = [to_data_uri(p) for p in (ref_paths or [])][: max_refs(model)]
        body = {"model": model, "prompt": prompt}
        if model.startswith("doubao-seedream"):
            table = SEEDREAM_SIZES_4K if res == "4K" else SEEDREAM_SIZES
            body["size"] = table.get(aspect, table["3:4"])
            body["watermark"] = False
        elif model.startswith("gpt-image"):
            body["size"] = GPT_IMAGE_SIZES.get(aspect, "1024x1536")
        else:
            body["aspect_ratio"] = aspect
        if refs:
            body["input_references"] = [
                {"type": "image_url", "image_url": {"url": u}} for u in refs
            ]
        try:
            data = self._post("/modelgo/images", body, timeout=300)
        except ModelGoError as e:
            # Seedream also has an OpenAI-compatible endpoint with an `image` field.
            if "model_protocol_not_offered" in str(e) and model.startswith("doubao-seedream"):
                body2 = {"model": model, "prompt": prompt,
                         "size": body.get("size", "2K"), "watermark": False}
                if refs:
                    body2["image"] = refs
                data = self._post("/images/generations", body2, timeout=300)
            else:
                raise
        items = data.get("data") or []
        if not items:
            raise ModelGoError("没有返回图片: %s" % str(data)[:500])
        item = items[0]
        if "error" in item:
            raise ModelGoError("生成失败: %s" % item["error"])
        if item.get("b64_json"):
            return base64.b64decode(item["b64_json"])
        r = requests.get(item["url"], timeout=120)
        r.raise_for_status()
        return r.content

    # ---------- video (async task) ----------
    def video_create(self, model, prompt, first_frame=None, ref_paths=None,
                     duration=5, resolution="720p", aspect="9:16", audio=True):
        body = {"model": model, "prompt": prompt, "duration": duration,
                "resolution": resolution, "aspect_ratio": aspect, "generate_audio": audio}
        if first_frame:
            body["frame_images"] = [{"type": "image_url", "frame_type": "first_frame",
                                     "image_url": {"url": to_data_uri(first_frame)}}]
        if ref_paths:
            body["input_references"] = [{"type": "image_url", "image_url": {"url": to_data_uri(p)}}
                                        for p in ref_paths[:4]]
        return self._post("/modelgo/videos", body, timeout=120)

    def video_get(self, task_id):
        r = self.s.get(API + "/videos/" + task_id, timeout=60)
        if r.status_code >= 400:
            raise ModelGoError("HTTP %s: %s" % (r.status_code, r.text[:300]))
        return r.json()

    def download(self, url):
        r = requests.get(url, timeout=300)
        r.raise_for_status()
        return r.content
