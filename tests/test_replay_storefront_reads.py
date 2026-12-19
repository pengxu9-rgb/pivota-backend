"""Keep the replay executable in CI without publishing merchant HTML."""
from hashlib import sha256
import json

import pytest

from scripts.replay_storefront_reads import replay


def test_complete_replay_is_hash_bound_time_pinned_and_checks_every_selection(tmp_path):
    roster, evidence = [], {}
    for i in range(1, 151):
        key = f"P{i:02d}"
        sku = f"00{i}"
        url = f"https://store.example/product/cup-{i}"
        roster.append(dict(id=key, url=url, variant_id=sku, price_minor=895, currency="USD",
                           market="US", quantity=1, available=True, label="positive" if i % 2 else "negative"))
        item = {"@type": "Product", "name": "Cup", "url": url, "sku": sku, "offers": {
            "@type": "Offer", "priceCurrency": "USD", "price": "8.95", "availability": "InStock",
            "priceValidUntil": "2020-01-02"}}
        text = f'<link rel="canonical" href="{url}"><script type="application/ld+json">{json.dumps(item)}</script>'
        text += "<p>Free shipping over $59</p>" if i % 2 else "<nav>Free shipping</nav>"
        raw = text.encode()
        (tmp_path / (key + ".html")).write_bytes(raw)
        evidence[key] = dict(url=url, body_sha256=sha256(raw).hexdigest(), checked_utc="2020-01-01T15:00:00Z")
    rows = replay(roster, evidence, tmp_path)
    assert len(rows) == 150 and all(r["status"] == "parsed" and r["price_minor"] == 895 for r in rows)
    assert sum(bool(r["offers"]) for r in rows) == 75
    with pytest.raises(ValueError, match="complete"):
        replay(roster[:-1], evidence, tmp_path)
    roster[0]["price_minor"] = 1
    with pytest.raises(ValueError, match="mismatch"):
        replay(roster, evidence, tmp_path)
    (tmp_path / "P01.html").write_bytes(b"changed")
    with pytest.raises(ValueError, match="hash mismatch"):
        replay(roster, evidence, tmp_path)
