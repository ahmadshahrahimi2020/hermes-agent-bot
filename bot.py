import json
import logging
import os
import subprocess
import time
import uuid
import urllib.request

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()
ALLOWED_USERS_RAW = os.environ.get("TELEGRAM_ALLOWED_USERS", "").strip()
ALLOWED_USERS = {int(x.strip()) for x in ALLOWED_USERS_RAW.split(",") if x.strip().isdigit()}
ENABLE_SHELL_TOOL = os.environ.get("ENABLE_SHELL_TOOL", "false").lower() == "true"

DATA_DIR = os.environ.get("HERMES_DATA_DIR", ".")
MEMORY_FILE = os.path.join(DATA_DIR, "memory.json")

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

TOOLS = []
if ENABLE_SHELL_TOOL:
    TOOLS.append({
        "type": "function",
        "function": {
            "name": "run_shell",
            "description": "Execute a bash command on the host Linux server.",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    })


def load_memory(chat_id):
    if not os.path.exists(MEMORY_FILE):
        return []
    try:
        with open(MEMORY_FILE, "r", encoding="utf-8") as f:
            all_mem = json.load(f)
        return all_mem.get(str(chat_id), [])
    except Exception:
        return []


def save_memory(chat_id, history):
    all_mem = {}
    if os.path.exists(MEMORY_FILE):
        try:
            with open(MEMORY_FILE, "r", encoding="utf-8") as f:
                all_mem = json.load(f)
        except Exception:
            all_mem = {}
    all_mem[str(chat_id)] = history[-12:]
    with open(MEMORY_FILE, "w", encoding="utf-8") as f:
        json.dump(all_mem, f, ensure_ascii=False, indent=2)


def tg_call(method, payload=None):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=35) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def send_msg(chat_id, text):
    for i in range(0, len(text), 3800):
        try:
            tg_call("sendMessage", {"chat_id": chat_id, "text": text[i:i + 3800]})
        except Exception as exc:
            logging.error("send_msg failed: %s", exc)


def run_shell_cmd(cmd):
    try:
        res = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=25)
        out = (res.stdout or "") + (("\nSTDERR:\n" + res.stderr) if res.stderr else "")
        return f"exit_code={res.returncode}\n{out.strip()[:3500]}"
    except Exception as exc:
        return f"error: {exc}"


def groq_transcribe(audio_bytes, filename="voice.ogg"):
    boundary = "----GroqBoundary" + uuid.uuid4().hex
    parts = []
    for name, val in [("model", "whisper-large-v3-turbo"), ("language", "fa"), ("response_format", "json")]:
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{val}\r\n".encode("utf-8"))
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{filename}\"\r\nContent-Type: audio/ogg\r\n\r\n".encode("utf-8")
        + audio_bytes
        + f"\r\n--{boundary}--\r\n".encode("utf-8")
    )
    req = urllib.request.Request(
        "https://api.groq.com/openai/v1/audio/transcriptions",
        data=b"".join(parts),
        headers={"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": f"multipart/form-data; boundary={boundary}", "User-Agent": "curl/8.0"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace")).get("text", "").strip()


def call_groq_chat(messages):
    last_err = None
    for model in ["qwen/qwen3.8-27b", "openai/gpt-oss-120b", "openai/gpt-oss-20b"]:
        try:
            body = {"model": model, "messages": messages, "temperature": 0.2, "max_tokens": 1000}
            if TOOLS:
                body["tools"] = TOOLS
                body["tool_choice"] = "auto"
            req = urllib.request.Request(
                "https://api.groq.com/openai/v1/chat/completions",
                data=json.dumps(body).encode("utf-8"),
                headers={"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json", "User-Agent": "curl/8.0"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception as exc:
            logging.warning("Model %s failed: %s", model, exc)
            last_err = exc
    raise last_err


def run_agent(chat_id, user_text):
    system_prompt = (
        "تو «هرمس نسخه ۲» (Hermes Agent v2)، دستیار هوشمند و عامل اتوماسیون اختصاصی احمد رحیمی هستی.\n"
        "پاسخ‌هایت باید روان، دقیق، شفاف و کاملاً بهینه برای صفحه‌خوان NVDA باشند (بدون ایموجی اضافه و بدون جدول پیچیده)."
    )
    history = load_memory(chat_id)
    messages = [{"role": "system", "content": system_prompt}] + history + [{"role": "user", "content": user_text}]

    final_reply = "انجام شد."
    for _ in range(5):
        data = call_groq_chat(messages)
        msg = data["choices"][0]["message"]
        messages.append(msg)
        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            final_reply = (msg.get("content") or "").strip() or "انجام شد."
            break
        for tc in tool_calls:
            if tc["function"]["name"] == "run_shell" and ENABLE_SHELL_TOOL:
                args = json.loads(tc["function"].get("arguments") or "{}")
                cmd = args.get("command", "")
                send_msg(chat_id, f"در حال اجرای دستور روی سرور: {cmd}")
                out = run_shell_cmd(cmd)
            else:
                out = "tool disabled"
            messages.append({"role": "tool", "tool_call_id": tc["id"], "content": out})

    history.append({"role": "user", "content": user_text})
    history.append({"role": "assistant", "content": final_reply})
    save_memory(chat_id, history)
    return final_reply


def handle_text(chat_id, text):
    clean = text.strip()
    if clean in ("/reset", "پاک کردن حافظه", "ریست حافظه"):
        save_memory(chat_id, [])
        send_msg(chat_id, "حافظه مکالمه هرمس پاک شد.")
        return
    if clean.startswith("/start"):
        send_msg(chat_id, "سلام! من «هرمس نسخه ۲» هستم با حافظه مکالمه، درک ویس فارسی و پشتیبان خودکار چندمدله.")
        return
    try:
        reply = run_agent(chat_id, clean)
        send_msg(chat_id, reply)
    except Exception as exc:
        send_msg(chat_id, f"خطا در پردازش درخواست: {exc}")


def handle_voice(chat_id, voice_obj):
    send_msg(chat_id, "ویس دریافت شد. در حال تبدیل صدا به متن...")
    try:
        f_info = tg_call("getFile", {"file_id": voice_obj["file_id"]})
        file_url = f"https://api.telegram.org/file/bot{TELEGRAM_BOT_TOKEN}/{f_info['result']['file_path']}"
        audio_bytes = urllib.request.urlopen(file_url, timeout=20).read()
        transcript = groq_transcribe(audio_bytes)
        if not transcript:
            send_msg(chat_id, "صدایی در ویس تشخیص داده نشد.")
            return
        send_msg(chat_id, f"متن ویس: «{transcript}»")
        handle_text(chat_id, transcript)
    except Exception as exc:
        send_msg(chat_id, f"خطا در پردازش ویس: {exc}")


def main():
    if not TELEGRAM_BOT_TOKEN or not GROQ_API_KEY:
        raise RuntimeError("TELEGRAM_BOT_TOKEN and GROQ_API_KEY environment variables are required.")
    logging.info("Starting Hermes Agent v2")
    offset = 0
    while True:
        try:
            res = tg_call("getUpdates", {"offset": offset, "timeout": 10})
            for upd in res.get("result", []):
                offset = upd["update_id"] + 1
                msg = upd.get("message")
                if not msg:
                    continue
                chat_id = msg["chat"]["id"]
                if ALLOWED_USERS and chat_id not in ALLOWED_USERS:
                    continue
                if "voice" in msg:
                    handle_voice(chat_id, msg["voice"])
                elif "text" in msg:
                    handle_text(chat_id, msg["text"])
        except Exception as exc:
            logging.error("Loop error: %s", exc)
            time.sleep(5)


if __name__ == "__main__":
    main()
