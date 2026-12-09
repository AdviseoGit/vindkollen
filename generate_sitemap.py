"""Regenerate sitemap.xml from the static page list and content/ markdown files."""

import os
from datetime import datetime

BASE_URL = "https://vindkoll.se"
SITEMAP_PATH = "sitemap.xml"

STATIC_PAGES = [
    ("/", "1.0", "weekly"),
    # Silo-ingångar: en per publik, högsta prioritet efter startsidan.
    ("/markagare", "0.95", "weekly"),
    ("/narboende", "0.95", "weekly"),
    ("/bevakning", "0.8", "weekly"),
    ("/kommun", "0.9", "weekly"),
    ("/juridisk-hjalp-arrendeavtal", "0.9", "monthly"),
    ("/for-byraer", "0.7", "monthly"),
    ("/for-projektorer", "0.7", "monthly"),
    ("/avtalskoll", "0.9", "monthly"),
    ("/avtalskoll/exempel", "0.8", "monthly"),
    ("/avtalsgranskning-vindkraftsarrende", "0.8", "monthly"),
    ("/kalkylator", "0.9", "weekly"),
    ("/arrendekalkylator", "0.9", "weekly"),
    ("/arrendera-ut-mark-till-solceller", "0.9", "monthly"),
    ("/solpark-arrende-ersattning", "0.8", "monthly"),
    ("/batterilager-arrende-ersattning", "0.8", "monthly"),
    ("/jamforelse-ersattning-vs-arrende", "0.9", "weekly"),
    ("/skillnad-arrende-intaktsdelning", "0.9", "monthly"),
    ("/om-sajten", "0.5", "monthly"),
    ("/integritetspolicy", "0.3", "yearly"),
    ("/kommun-dashboard", "0.9", "monthly"),
    ("/intaktsdelning-vindkraft", "0.9", "monthly"),
    ("/sa-far-du-vindkraft-pa-din-mark", "0.7", "monthly"),
    ("/fordelar-med-vindkraft", "0.7", "monthly"),
    ("/arrendeavtal-vindkraft", "0.7", "monthly"),
    ("/guider/nackdelar-med-vindkraft", "0.8", "monthly"),
    ("/ersattning-for-vindkraft", "0.8", "monthly"),
    ("/guider/bygga-vindkraftverk-steg-for-steg", "0.8", "monthly"),
    ("/paverkar-vindkraft-fastighetsvarde", "0.8", "monthly"),
    ("/skatt-vindkraftersattning", "0.8", "monthly"),
    ("/guider/bygdepeng-guide-2026", "0.8", "monthly"),
    ("/guider/bygdepeng-och-kommunersattning-2026", "0.8", "monthly"),
    ("/guider/vindkraftsersattning-2026", "0.8", "monthly"),
    ("/kommunersattning-vindkraft-2026", "0.8", "monthly"),
    ("/ersattningsnivaer-region-for-region", "0.8", "monthly"),
    ("/bullerniva-minimiavstand-vindkraft", "0.8", "monthly"),
    ("/avveckling-och-atervinning-vindkraft", "0.8", "monthly"),
    ("/llms.txt", "0.5", "monthly"),
    ("/nio-verkshojder-ersattning", "0.8", "monthly"),
    ("/arrende-vindkraft-vs-solpark", "0.8", "monthly"),
    ("/bygdepeng-vindkraft-regler-2026", "0.8", "monthly"),
    ("/havsbaserad-vindkraft-ersattning", "0.8", "monthly"),
    ("/ratt-till-inlosen-fastighet-vindkraft", "0.8", "monthly"),
    ("/kommunersattning-kalkylator", "0.7", "monthly"),
    ("/kopa-andelar-i-vindkraft-2026", "0.8", "monthly"),
    ("/fastighetsskatt-vindkraft-2026", "0.8", "monthly"),
    ("/ersattningsmodeller-vindkraft", "0.8", "monthly"),
    ("/ersattning-vindkraft", "0.8", "monthly"),
    ("/arrendera-ut-mark-for-vindkraftverk", "0.8", "monthly"),
    ("/salja-vindkraftverk-andelar-elcertifikat", "0.8", "monthly"),
]

# lastmod som ska sättas explicit (bara när innehållet faktiskt ändrats).
LASTMOD_OVERRIDE = {
    "/markagare": "2026-12-03",
    "/arrendekalkylator": "2026-12-03",
    "/avtalskoll": "2026-12-08",
    "/avtalskoll/exempel": "2026-12-03",
    "/ersattning-for-vindkraft": "2026-12-09",
    "/arrendera-ut-mark-for-vindkraftverk": "2026-12-09",
    "/arrendeavtal-vindkraft": "2026-12-03",
    "/avtalsgranskning-vindkraftsarrende": "2026-12-03",
    "/arrendera-ut-mark-till-solceller": "2026-12-03",
}


def _existing_lastmod() -> dict:
    """Befintliga lastmod ur sitemap.xml, så orörda sidor inte bumpas vid omgenerering."""
    import re
    try:
        xml = open(SITEMAP_PATH, encoding="utf-8").read()
    except OSError:
        return {}
    pattern = r"<loc>%s([^<]*)</loc>\s*<lastmod>([^<]*)</lastmod>" % re.escape(BASE_URL)
    return dict(re.findall(pattern, xml))


def generate_sitemap() -> None:
    today = datetime.now().strftime("%Y-%m-%d")
    existing = _existing_lastmod()
    urls = []

    for path, priority, freq in STATIC_PAGES:
        urls.append(
            f"""
    <url>
        <loc>{BASE_URL}{path}</loc>
        <lastmod>{LASTMOD_OVERRIDE.get(path) or existing.get(path) or today}</lastmod>
        <changefreq>{freq}</changefreq>
        <priority>{priority}</priority>
    </url>"""
        )

    sitemap_content = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f'{"".join(urls)}\n'
        "</urlset>\n"
    )

    with open(SITEMAP_PATH, "w", encoding="utf-8") as f:
        f.write(sitemap_content)
    print(f"Sitemap generated at {SITEMAP_PATH}")

if __name__ == "__main__":
    generate_sitemap()
