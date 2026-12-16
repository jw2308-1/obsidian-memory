"""Run Apple NaturalLanguage out of process so native failures fail open."""
from functools import lru_cache
import json
import math
import re
import subprocess
from pathlib import Path


def language_of(text):
    return 'zh-Hans' if re.search(r'[\u3400-\u9fff]', text) else 'en'


@lru_cache(maxsize=256)
def embed(text, language):
    helper = Path(__file__).with_name('embed-macos')
    if not helper.is_file() or not text.strip():
        return None
    p = subprocess.run([str(helper), language], input=text[:1800], text=True,
                       capture_output=True, timeout=2.5, check=False)
    if p.returncode:
        return None
    v = json.loads(p.stdout)
    norm = math.sqrt(sum(x*x for x in v))
    return [x/norm for x in v] if norm and math.isfinite(norm) else None
