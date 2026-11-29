import base64
import json
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape
from PIL import Image
from playwright.sync_api import sync_playwright

from core.paths import TEMPLATES_DIR, WEAPON_TYPES_DIR, get_runtime_paths

RUNTIME_PATHS = get_runtime_paths()
DATA_PATH = RUNTIME_PATHS.data_dir / "sample_char.json"
OUTPUT_DIR = RUNTIME_PATHS.output_dir


def load_weapon_type_icon_uri(weapon_type: str) -> str:
    wt = (weapon_type or "").strip()
    if not wt:
        return ""
    icon_path = WEAPON_TYPES_DIR / f"{wt}.png"
    if not icon_path.exists():
        return ""
    return f"data:image/png;base64,{base64.b64encode(icon_path.read_bytes()).decode('ascii')}"


def fmt_count(value: int | str) -> str:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return str(value)
    if n >= 10000:
        w = n / 10000
        return f"{int(w)}万" if w.is_integer() else f"{w:.1f}万"
    return str(n)


def rewrite_local_paths(obj: Any) -> Any:
    """Convert 'assets/...' paths into file:// URIs relative to the plugin data directory."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k.endswith("_local") and isinstance(v, str) and v:
                p = Path(v)
                asset_file = p if p.is_absolute() else (RUNTIME_PATHS.data_dir / p)
                if not asset_file.exists():
                    raise FileNotFoundError(f"Missing referenced asset: {asset_file}")
                out[k] = asset_file.resolve().as_uri()
            else:
                out[k] = rewrite_local_paths(v)
        return out
    if isinstance(obj, list):
        return [rewrite_local_paths(item) for item in obj]
    return obj


def main():
    if not DATA_PATH.exists():
        raise FileNotFoundError(f"Data file not found: {DATA_PATH}. Run fetch_one.py first.")

    raw_data = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    context_data = rewrite_local_paths(raw_data)
    char_info = context_data.get("character")
    if isinstance(char_info, dict):
        char_info["weapon_type_icon_uri"] = load_weapon_type_icon_uri(char_info.get("weapon_type", ""))

    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=select_autoescape(["html", "xml"]),
    )
    env.filters["fmt_count"] = fmt_count
    template = env.get_template("card.html")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    html_out = OUTPUT_DIR / "preview.html"
    png_out = OUTPUT_DIR / "preview.png"

    rendered_html = template.render(**context_data)
    html_out.write_text(rendered_html, encoding="utf-8")
    print(f"Rendered HTML -> {html_out}")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(
            viewport={"width": 900, "height": 1200},
            device_scale_factor=2,
        )
        page.goto(html_out.resolve().as_uri(), wait_until="networkidle")
        page.evaluate("() => document.fonts.ready")
        page.wait_for_timeout(400)

        broken_imgs = page.evaluate(
            """() => {
                return Array.from(document.querySelectorAll('img'))
                    .filter(img => !img.complete || img.naturalWidth === 0)
                    .map(img => img.getAttribute('src'));
            }"""
        )
        if broken_imgs:
            browser.close()
            raise RuntimeError(f"Broken images detected: {broken_imgs}")

        total_imgs = page.evaluate("() => document.querySelectorAll('img').length")
        card = page.locator("#card-root")
        box = card.bounding_box()
        card.screenshot(path=str(png_out))
        browser.close()

    with Image.open(png_out) as im:
        px_w, px_h = im.size
    size_kb = png_out.stat().st_size / 1024
    print(f"Verified {total_imgs} images loaded (0 broken).")
    print(f"Card bounding box: {box['width']}x{box['height']} CSS px")
    print(f"Saved PNG -> {png_out} ({px_w}x{px_h} px, {size_kb:.1f} KB)")


if __name__ == "__main__":
    main()
