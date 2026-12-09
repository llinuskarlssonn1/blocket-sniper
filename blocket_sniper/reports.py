"""
HTML report generation and synchronization for sold baseline listings.
Automatically maintains:
1. Clean 2-level hierarchy: `reports/<Generation>/<Submodel>/<phone_key>.html`
2. A single unified `reports/index.html` dashboard grouped and sorted by model
"""

import html
from pathlib import Path
import re
import statistics
from typing import Any, Dict, List, Optional, Set, Tuple

from blocket_sniper.config import StorageConfig
from blocket_sniper.storage import StorageManager


def sanitize_filename(name: str) -> str:
    """Sanitize a string into a safe Windows/POSIX filename or folder name."""
    cleaned = re.sub(r'[<>:"/\\|?*]+', "_", name).strip().strip(".")
    return re.sub(r"\s+", " ", cleaned) or "Unknown"


def get_generation_folder_name(phone_key: str) -> str:
    """Extract the top-level generation folder (e.g. 'iPhone 13', 'iPhone SE')."""
    match = re.match(r"^(iPhone\s+(?:\d+|SE|XR|XS|X))\b", phone_key.strip(), re.IGNORECASE)
    if match:
        parts = match.group(1).split()
        if len(parts) == 2:
            gen = parts[1].upper() if parts[1].lower() in {"se", "xr", "xs", "x"} else parts[1]
            return f"iPhone {gen}"
    return "Other"


def get_model_folder_name(phone_key: str) -> str:
    """
    Extract the submodel name from `phone_key` (e.g. 'iPhone 13 Mini',
    'iPhone 16 Pro', 'iPhone 16 Pro Max', 'iPhone SE').
    """
    stripped = re.sub(
        r"\s+(?:32|64|128|256|512)\s*GB$|\s+[12]\s*TB$",
        "",
        phone_key.strip(),
        flags=re.IGNORECASE,
    ).strip()
    return stripped or "Other"


def get_variant_report_path(reports_dir: Path, phone_key: str) -> Path:
    """Return `reports/<Generation>/<Submodel>/<phone_key>.html`."""
    gen_folder = sanitize_filename(get_generation_folder_name(phone_key))
    sub_folder = sanitize_filename(get_model_folder_name(phone_key))
    file_name = sanitize_filename(phone_key) + ".html"
    return reports_dir / gen_folder / sub_folder / file_name


def _variant_sort_key(phone_key: str) -> Tuple[int, int, int, str]:
    """Sort naturally by generation, submodel tier, and storage capacity."""
    gen_name = get_generation_folder_name(phone_key)
    gen_token = gen_name.replace("iPhone", "").strip().upper()
    if gen_token.isdigit():
        gen_rank = int(gen_token)
    elif gen_token in {"X", "XR", "XS"}:
        gen_rank = 10
    elif gen_token == "SE":
        gen_rank = 90
    else:
        gen_rank = 99

    submodel = get_model_folder_name(phone_key).lower()
    if "pro max" in submodel:
        tier_rank = 5
    elif "pro" in submodel:
        tier_rank = 4
    elif "air" in submodel:
        tier_rank = 3
    elif "plus" in submodel:
        tier_rank = 2
    elif "mini" in submodel:
        tier_rank = 1
    else:
        tier_rank = 0

    storage_rank = 99999
    m_gb = re.search(r"\b(\d+)\s*GB\b", phone_key, re.IGNORECASE)
    m_tb = re.search(r"\b(\d+)\s*TB\b", phone_key, re.IGNORECASE)
    if m_gb:
        storage_rank = int(m_gb.group(1))
    elif m_tb:
        storage_rank = int(m_tb.group(1)) * 1024

    return (gen_rank, tier_rank, storage_rank, phone_key)


_SHARED_STYLES = """
    body { font-family: system-ui, -apple-system, sans-serif; background: #0f172a; color: #e2e8f0; margin: 0; padding: 24px; }
    .wrap { max-width: 1120px; margin: 0 auto; }
    h1 { margin: 0 0 6px; font-size: 1.5rem; }
    h2 { margin: 24px 0 10px; font-size: 1.15rem; color: #f8fafc; border-bottom: 1px solid #334155; padding-bottom: 6px; }
    .summary { color: #94a3b8; margin-bottom: 18px; }
    .badge { display: inline-block; padding: 2px 8px; border-radius: 999px; background: #1e293b; border: 1px solid #334155; color: #38bdf8; font-size: 0.82rem; font-weight: 600; }
    .badge.ready { color: #4ade80; border-color: #166534; background: #052e16; }
    .badge.empty { color: #94a3b8; }
    .card { background: #1e293b; border: 1px solid #334155; border-radius: 10px; padding: 14px 16px; margin-bottom: 12px; }
    .card-head { display: flex; justify-content: space-between; gap: 16px; align-items: flex-start; flex-wrap: wrap; }
    h3 { margin: 0 0 4px; font-size: 1.02rem; color: #f8fafc; }
    .meta { font-size: 0.85rem; color: #94a3b8; }
    .price { font-size: 1.12rem; font-weight: 700; color: #38bdf8; white-space: nowrap; }
    .muted { color: #94a3b8; font-weight: 400; font-size: 0.85rem; }
    .desc { white-space: pre-wrap; font-family: inherit; background: #0f172a; padding: 11px 12px; border-radius: 8px; border: 1px solid #334155; margin: 10px 0; line-height: 1.45; }
    .photos { display: flex; flex-wrap: wrap; gap: 8px; }
    .photos img { height: 140px; width: auto; border-radius: 6px; border: 1px solid #475569; object-fit: cover; background: #0f172a; }
    a { color: #7dd3fc; text-decoration: none; }
    a:hover { text-decoration: underline; }
"""


def _render_comp_card(idx: int, comp: Dict[str, Any]) -> str:
    """Render one sold listing card shared by variant pages and index.html."""
    price_str = f"{comp['price']:,} SEK".replace(",", " ")
    drop_badge = ""
    if comp.get("initial_price") and comp["initial_price"] > comp["price"]:
        init_str = f"{comp['initial_price']:,} SEK".replace(",", " ")
        drop_badge = f' <span class="muted">(dropped from {html.escape(init_str)})</span>'

    photos = [u for u in comp.get("image_urls", []) if u.startswith(("http://", "https://"))]
    photos_html = (
        "".join(
            f'<a href="{html.escape(u)}" target="_blank" rel="noopener">'
            f'<img src="{html.escape(u)}" alt="Photo" loading="lazy" '
            f'onerror="this.style.display=\'none\';">'
            f"</a>"
            for u in photos
        )
        if photos
        else '<p class="muted">No cached photo URLs.</p>'
    )
    desc_text = html.escape(comp.get("description") or "(Description not fetched)")
    ad_url = html.escape(comp.get("url") or "")
    loc = html.escape(comp.get("location") or "Unknown")
    sold_at = html.escape(str(comp.get("sold_at") or "Unknown"))

    return (
        f'<article class="card">'
        f'<div class="card-head">'
        f'<div><h3>#{idx} [{html.escape(str(comp["id"]))}] {html.escape(comp["heading"])}</h3>'
        f'<div class="meta">Sold: {sold_at} &bull; Location: {loc} &bull; '
        f'<a href="{ad_url}" target="_blank" rel="noopener">Blocket link</a></div></div>'
        f'<div class="price">{html.escape(price_str)}{drop_badge}</div>'
        f'</div>'
        f'<pre class="desc">{desc_text}</pre>'
        f'<div class="photos">{photos_html}</div>'
        f'</article>'
    )


def build_sold_comps_html(
    phone_key: str,
    comps: List[Dict[str, Any]],
    median_price: Optional[float],
    min_samples: int = 5,
) -> str:
    """Render a self-contained HTML comparison page for one `phone_key`."""
    median_str = f"{median_price:,.0f} SEK".replace(",", " ") if median_price else "N/A"
    is_ready = len(comps) >= min_samples
    badge_cls = "badge ready" if is_ready else "badge"
    status_badge = f"READY ({len(comps)}/{min_samples}+)" if is_ready else f"COLLECTING ({len(comps)}/{min_samples})"
    cards_html = "".join(_render_comp_card(idx, comp) for idx, comp in enumerate(comps, start=1))

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Sold Comps: {html.escape(phone_key)}</title>
  <style>{_SHARED_STYLES}</style>
</head>
<body>
  <div class="wrap">
    <p><a href="../../index.html">&larr; All Submodels (index)</a></p>
    <h1>Sold Baseline Comps: {html.escape(phone_key)} <span class="{badge_cls}">{html.escape(status_badge)}</span></h1>
    <div class="summary">Rolling Median: <strong>{html.escape(median_str)}</strong> &bull; Samples: <strong>{len(comps)}</strong> (Note: Blocket CDN photo URLs may expire after an ad is deleted.)</div>
    {cards_html}
  </div>
</body>
</html>
"""


def build_index_html(
    variants_data: List[Dict[str, Any]],
    min_samples: int = 5,
) -> str:
    """
    Render the single master `reports/index.html` page grouped by model generation
    and submodel, defaulting to variants with sold comps to keep the view tidy.
    """
    sold_variants = [v for v in variants_data if v["comps"]]
    total_sold_counted = sum(len(v["comps"]) for v in sold_variants)
    ready_count = sum(1 for v in sold_variants if len(v["comps"]) >= min_samples)

    generations_seen: List[str] = []
    for v in variants_data:
        if v["generation"] not in generations_seen:
            generations_seen.append(v["generation"])

    gen_buttons = "".join(
        f'<button class="btn gen-btn" data-gen="{html.escape(g.lower())}">{html.escape(g)}</button>'
        for g in generations_seen
    )

    rows_html: List[str] = []
    sections_by_gen: Dict[str, List[str]] = {}

    for v in variants_data:
        pk = v["phone_key"]
        gen = v["generation"]
        submodel = v["submodel"]
        comps = v["comps"]
        active_cnt = v["active_count"]
        sold_cnt = len(comps)
        is_ready = sold_cnt >= min_samples
        state = "ready" if is_ready else ("sold" if sold_cnt > 0 else "empty")
        hidden_default = " hidden" if state == "empty" else ""

        if comps:
            prices = [c["price"] for c in comps]
            med_val = float(statistics.median(prices))
            med_str = f"{med_val:,.0f} SEK".replace(",", " ")
            rng_str = f"{min(prices):,} - {max(prices):,} SEK".replace(",", " ")
            badge_cls = "badge ready" if is_ready else "badge"
            badge_text = f"READY ({sold_cnt})" if is_ready else f"{sold_cnt}/{min_samples}"
            rel_link = html.escape(v["rel_path"])
            link_cell = f'<a href="{rel_link}">Open page</a>'
            cards = "".join(_render_comp_card(idx, c) for idx, c in enumerate(comps, start=1))
            sections_by_gen.setdefault(gen, []).append(
                f'<details class="variant-section" data-key="{html.escape(pk.lower())}" '
                f'data-gen="{html.escape(gen.lower())}" data-state="{state}"'
                f'{" open" if total_sold_counted <= 25 else ""}>'
                f'<summary>'
                f'<span><strong>{html.escape(pk)}</strong></span>'
                f'<span><span class="{badge_cls}">{html.escape(badge_text)}</span> '
                f'<strong>{html.escape(med_str)}</strong> <span class="muted">({html.escape(rng_str)})</span> '
                f'&bull; {link_cell}</span>'
                f'</summary>'
                f'<div class="section-body">{cards}</div>'
                f'</details>'
            )
        else:
            med_str = "—"
            rng_str = "—"
            badge_cls = "badge empty"
            badge_text = f"0/{min_samples}"
            link_cell = '<span class="muted">No sales yet</span>'

        rows_html.append(
            f'<tr class="variant-row{hidden_default}" data-key="{html.escape(pk.lower())}" '
            f'data-gen="{html.escape(gen.lower())}" data-state="{state}">'
            f'<td>{html.escape(gen)}</td>'
            f'<td>{html.escape(submodel)}</td>'
            f'<td><strong>{html.escape(pk)}</strong></td>'
            f'<td><span class="{badge_cls}">{html.escape(badge_text)}</span></td>'
            f'<td>{active_cnt}</td>'
            f'<td>{html.escape(med_str)}</td>'
            f'<td>{html.escape(rng_str)}</td>'
            f'<td>{link_cell}</td>'
            f'</tr>'
        )

    grouped_sections_html: List[str] = []
    for gen in generations_seen:
        sec_list = sections_by_gen.get(gen)
        if not sec_list:
            continue
        grouped_sections_html.append(
            f'<div class="gen-group" data-gen="{html.escape(gen.lower())}">'
            f'<h2>{html.escape(gen)}</h2>'
            f'{"".join(sec_list)}'
            f'</div>'
        )

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Blocket Sniper - All Submodels Sold Baseline</title>
  <style>
    {_SHARED_STYLES}
    .toolbar {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 10px; }}
    .toolbar input {{ flex: 1 1 240px; padding: 8px 12px; border-radius: 8px; border: 1px solid #334155; background: #1e293b; color: #f8fafc; font-size: 0.95rem; }}
    .btn {{ padding: 6px 11px; border-radius: 8px; border: 1px solid #334155; background: #1e293b; color: #e2e8f0; cursor: pointer; font-size: 0.85rem; }}
    .btn.active {{ border-color: #38bdf8; color: #38bdf8; background: #0b192c; }}
    table {{ width: 100%; border-collapse: collapse; margin-bottom: 22px; background: #1e293b; border-radius: 10px; overflow: hidden; }}
    th, td {{ text-align: left; padding: 9px 12px; border-bottom: 1px solid #334155; font-size: 0.9rem; }}
    th {{ background: #0b1220; color: #94a3b8; font-weight: 600; }}
    details.variant-section {{ background: #162032; border: 1px solid #334155; border-radius: 10px; margin-bottom: 10px; }}
    details.variant-section > summary {{ list-style: none; cursor: pointer; padding: 11px 16px; display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; }}
    details.variant-section > summary::-webkit-details-marker {{ display: none; }}
    .section-body {{ padding: 0 14px 12px; }}
    .hidden {{ display: none !important; }}
  </style>
</head>
<body>
  <div class="wrap">
    <h1>Blocket Sniper &mdash; Sold Baselines by Model</h1>
    <div class="summary">
      Models with Sales: <strong>{len(sold_variants)}</strong> &bull;
      Ready for Deal-Finder (5+ sold): <strong>{ready_count}</strong> &bull;
      Counted Sold Listings: <strong>{total_sold_counted}</strong>
      (Auto-updated after every cycle; Blocket CDN photos may expire after deletion.)
    </div>

    <div class="toolbar">
      <input id="search" type="search" placeholder="Filter by model or storage (e.g. 16 Pro, 13 Mini, 256GB)...">
      <button class="btn state-btn active" data-filter="has-sold">Has Sold ({len(sold_variants)})</button>
      <button class="btn state-btn" data-filter="ready">Ready 5+ ({ready_count})</button>
      <button class="btn state-btn" data-filter="all">All Tracked ({len(variants_data)})</button>
      <button class="btn" id="toggle-all" type="button">Expand / Collapse All</button>
    </div>

    <div class="toolbar">
      <button class="btn gen-btn active" data-gen="all">All Models</button>
      {gen_buttons}
    </div>

    <table>
      <thead>
        <tr>
          <th>Model</th>
          <th>Submodel</th>
          <th>Variant</th>
          <th>Sold</th>
          <th>Active</th>
          <th>Rolling Median</th>
          <th>Sold Range</th>
          <th>Page</th>
        </tr>
      </thead>
      <tbody>
        {''.join(rows_html) if rows_html else '<tr><td colspan="8" class="muted">No tracked variants yet.</td></tr>'}
      </tbody>
    </table>

    {''.join(grouped_sections_html) if grouped_sections_html else '<p class="muted">No clean sold listings yet.</p>'}
  </div>
  <script>
    (function() {{
      const searchEl = document.getElementById('search');
      const stateBtns = document.querySelectorAll('.state-btn');
      const genBtns = document.querySelectorAll('.gen-btn');
      const toggleBtn = document.getElementById('toggle-all');
      let activeFilter = 'has-sold';
      let activeGen = 'all';

      function applyFilter() {{
        const q = (searchEl.value || '').trim().toLowerCase();
        document.querySelectorAll('.variant-row, .variant-section').forEach(el => {{
          const key = el.getAttribute('data-key') || '';
          const gen = el.getAttribute('data-gen') || '';
          const state = el.getAttribute('data-state') || '';
          const matchesText = !q || key.includes(q);
          const matchesGen = activeGen === 'all' || gen === activeGen;
          const matchesState = activeFilter === 'all'
            || (activeFilter === 'ready' && state === 'ready')
            || (activeFilter === 'has-sold' && (state === 'ready' || state === 'sold'));
          el.classList.toggle('hidden', !(matchesText && matchesGen && matchesState));
        }});

        document.querySelectorAll('.gen-group').forEach(grp => {{
          const visible = grp.querySelectorAll('.variant-section:not(.hidden)').length > 0;
          grp.classList.toggle('hidden', !visible);
        }});
      }}

      searchEl.addEventListener('input', applyFilter);
      stateBtns.forEach(btn => btn.addEventListener('click', () => {{
        stateBtns.forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        activeFilter = btn.getAttribute('data-filter');
        applyFilter();
      }}));
      genBtns.forEach(btn => btn.addEventListener('click', () => {{
        genBtns.forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        activeGen = btn.getAttribute('data-gen');
        applyFilter();
      }}));
      toggleBtn.addEventListener('click', () => {{
        const secs = Array.from(document.querySelectorAll('details.variant-section:not(.hidden)'));
        const anyClosed = secs.some(d => !d.open);
        secs.forEach(d => {{ d.open = anyClosed; }});
      }});
      applyFilter();
    }})();
  </script>
</body>
</html>
"""


def write_report_if_changed(output_path: Path, content: str) -> bool:
    """Write `content` to `output_path` only when missing or modified. Returns True if written."""
    if output_path.exists():
        try:
            if output_path.read_text(encoding="utf-8") == content:
                return False
        except OSError:
            pass
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(content, encoding="utf-8")
    return True


def render_sold_comps_html(
    phone_key: str,
    comps: List[Dict[str, Any]],
    median_price: Optional[float],
    output_path: Path,
    min_samples: int = 5,
) -> Path:
    """Write a self-contained HTML comparison page of sold baseline listings."""
    content = build_sold_comps_html(
        phone_key=phone_key,
        comps=comps,
        median_price=median_price,
        min_samples=min_samples,
    )
    write_report_if_changed(output_path, content)
    return output_path


def sync_sold_reports(
    storage: StorageManager,
    storage_config: StorageConfig,
    min_price: int = 1500,
) -> Dict[str, int]:
    """
    Synchronize `reports/<Generation>/<Submodel>/<phone_key>.html` and `reports/index.html`
    so they always reflect the exact rolling sold baselines across all submodels.
    Automatically removes stale report files and empty folders.
    """
    if not storage_config.reports_dir:
        return {"variants": 0, "written": 0, "removed": 0}

    reports_root = Path(storage_config.reports_dir)
    reports_root.mkdir(parents=True, exist_ok=True)

    sold_variants = storage.get_sold_variants_summary(
        model_filter=None,
        min_price=min_price,
        min_samples=storage_config.min_sold_samples,
        window_days=storage_config.median_window_days,
        max_samples=storage_config.median_max_samples,
        fallback_days=storage_config.median_fallback_days,
    )
    active_counts = storage.get_active_variant_counts(min_price=min_price)

    sold_by_key = {v["phone_key"]: v for v in sold_variants}
    all_keys = sorted(set(sold_by_key.keys()) | set(active_counts.keys()), key=_variant_sort_key)

    expected_paths: Set[Path] = set()
    written = 0
    variants_data: List[Dict[str, Any]] = []

    for phone_key in all_keys:
        comps: List[Dict[str, Any]] = []
        rel_path = ""
        if phone_key in sold_by_key:
            comps = storage.get_sold_baseline_listings(
                phone_key=phone_key,
                min_price=min_price,
                min_samples=storage_config.min_sold_samples,
                window_days=storage_config.median_window_days,
                max_samples=storage_config.median_max_samples,
                fallback_days=storage_config.median_fallback_days,
            )

        if comps:
            prices = [c["price"] for c in comps]
            median_price = float(statistics.median(prices))
            target_path = get_variant_report_path(reports_root, phone_key)
            rel_path = target_path.relative_to(reports_root).as_posix()
            content = build_sold_comps_html(
                phone_key=phone_key,
                comps=comps,
                median_price=median_price,
                min_samples=storage_config.min_sold_samples,
            )
            if write_report_if_changed(target_path, content):
                written += 1
            expected_paths.add(target_path.resolve())

        variants_data.append({
            "phone_key": phone_key,
            "generation": get_generation_folder_name(phone_key),
            "submodel": get_model_folder_name(phone_key),
            "comps": comps,
            "active_count": active_counts.get(phone_key, 0),
            "rel_path": rel_path,
        })

    index_path = reports_root / "index.html"
    index_html = build_index_html(variants_data, min_samples=storage_config.min_sold_samples)
    if write_report_if_changed(index_path, index_html):
        written += 1
    expected_paths.add(index_path.resolve())

    removed = 0
    for existing_html in reports_root.rglob("*.html"):
        if existing_html.resolve() not in expected_paths:
            try:
                existing_html.unlink()
                removed += 1
            except OSError:
                pass

    # Prune empty folders after removing stale reports
    for folder in sorted(reports_root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if folder.is_dir():
            try:
                if not any(folder.iterdir()):
                    folder.rmdir()
            except OSError:
                pass

    return {"variants": len(sold_by_key), "written": written, "removed": removed}
