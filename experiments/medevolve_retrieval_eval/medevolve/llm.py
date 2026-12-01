"""Minimal client for an OpenAI-compatible chat completion endpoint (JSON mode)."""
import json
import os
import urllib.request


def api_key(cfg):
    key = os.getenv(cfg['llm']['api_key_env'])
    if not key:
        raise SystemExit(f"Set {cfg['llm']['api_key_env']} (see .env.example)")
    return key


def chat(cfg, model, messages, **options):
    """Returns (content, finish_reason). HTTP errors propagate."""
    body = json.dumps(dict(model=model, temperature=0, response_format={'type': 'json_object'}, messages=messages,
                           stream=False, **options)).encode()
    request = urllib.request.Request(cfg['llm']['base_url'].rstrip('/') + '/chat/completions', body,
                                     {'Authorization': 'Bearer ' + api_key(cfg), 'Content-Type': 'application/json'})
    with urllib.request.urlopen(request, timeout=cfg['llm']['timeout']) as response:
        choice = json.load(response)['choices'][0]
    return choice['message']['content'], choice.get('finish_reason')


def strip_fence(content):
    text = (content or '').strip()
    if text.startswith('```'):
        text = text.split('\n', 1)[1].rsplit('```', 1)[0]
    return text
