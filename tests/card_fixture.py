"""模拟同步的文件发布顺序，与实际写卡一致，不能依赖两次写入之间的时钟精度。"""
import json

from core.card_transaction import card_guard
from core.storage import atomic_write_text, staging_file


def publish_card(gp, stem, data, image=b"fixture"):
    with card_guard(gp):
        with staging_file(gp.cards_dir / f"{stem}.png") as tmp:
            tmp.write_bytes(image)
        atomic_write_text(gp.chars_dir / f"{stem}.json", json.dumps(data, ensure_ascii=False))
