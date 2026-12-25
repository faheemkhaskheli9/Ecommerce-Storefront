"""Routes for the seo area, moved verbatim from main.py (issue #57)."""

import os
from fastapi import APIRouter, Depends, HTTPException, Response, Request
from fastapi.responses import HTMLResponse
from html import escape
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from database import get_db
from models import Product, Review, Store
import media
from main import json_for_script, storefront_url

router = APIRouter()


@router.get("/sitemap.xml")
def sitemap(request: Request, db: Session = Depends(get_db)):
    # ponytail: one sitemap capped by the protocol at 50k URLs; switch to a sitemap index paged per store past that.
    rows = db.execute(
        select(Store.slug, Store.custom_domain, Store.domain_verification_token, Product.id)
        .outerjoin(Product, (Product.store_id == Store.id) & Product.published.is_(True))
        .where(Store.suspended_at.is_(None))
        .order_by(Store.slug, Product.id)
    ).all()
    base = os.getenv("PUBLIC_APP_URL", "http://localhost:8788").rstrip("/")
    urls = []
    for i, row in enumerate(rows):  # rows are (store, product|None) sorted by slug; the store URL leads each group
        if not i or rows[i - 1].slug != row.slug:
            urls.append(storefront_url(row, base))
        if row.id:
            urls.append(storefront_url(row, base, row.id))
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        + '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + "".join(f"<url><loc>{escape(url)}</loc></url>" for url in urls)
        + "</urlset>"
    )
    return Response(content=xml, media_type="application/xml", headers={"Cache-Control": "public, max-age=300"})


@router.get("/stores/{slug}/products/{product_id}/share", response_class=HTMLResponse)
def product_share_page(slug: str, product_id: int, request: Request, db: Session = Depends(get_db)):
    """Static preview page for link crawlers (WhatsApp/Facebook run no JS); browsers are redirected to the storefront."""
    product = db.scalar(
        select(Product).join(Store).where(Store.slug == slug.lower(), Product.id == product_id, Product.published.is_(True), Store.suspended_at.is_(None))
    )
    if not product:
        raise HTTPException(404, "Product not found")
    store = product.store
    target = storefront_url(store, os.getenv("PUBLIC_APP_URL", "http://localhost:8788").rstrip("/"), product.id)
    # Config origin + path only: request.url is http:// behind the proxy and echoes fbclid/utm, splitting OG objects.
    share = os.getenv("API_PUBLIC_URL", "http://127.0.0.1:8000").rstrip("/") + request.url.path  # never the Host header: this page is publicly cached
    image = media.public_url(product.image_key) if product.image_key else None
    variants = product.variants
    in_stock = any(v.inventory > 0 for v in variants) if variants else product.inventory > 0
    # Mirrors the storefront card and the price sort: the lowest price the product can be bought at.
    price = f"{min((v.price if v.price is not None else product.price) for v in variants) if variants else product.price:.2f}"
    description = product.description or f"{product.name} from {store.name}"
    rating_avg, rating_count = db.execute(
        select(func.avg(Review.rating), func.count(Review.id)).where(Review.product_id == product.id, Review.store_id == store.id, Review.status == "approved")
    ).one()
    ld = {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": product.name,
        "description": description,
        **({"image": [image]} if image else {}),
        "url": target,
        **(
            {"aggregateRating": {"@type": "AggregateRating", "ratingValue": round(float(rating_avg), 1), "reviewCount": int(rating_count)}}
            if rating_count
            else {}
        ),
        "offers": {
            "@type": "Offer",
            "price": price,
            "priceCurrency": store.currency,
            "availability": f"https://schema.org/{'InStock' if in_stock else 'OutOfStock'}",
            "url": target,
        },
    }

    def e(value):
        return escape(str(value), quote=True)

    title = f"{product.name} · {store.name}"
    summary = description if len(description) <= 200 else description[:200].rsplit(" ", 1)[0].rstrip() + "…"
    image_meta = f'<meta property="og:image" content="{e(image)}"><meta name="twitter:image" content="{e(image)}">' if image else ""
    html = (
        f'<!doctype html><html><head><meta charset="utf-8"><title>{e(title)}</title>'
        f'<meta name="description" content="{e(summary)}"><meta property="og:type" content="product">'
        f'<meta property="og:title" content="{e(title)}"><meta property="og:description" content="{e(summary)}">'
        f'<meta property="og:url" content="{e(share)}">{image_meta}'
        f'<meta property="product:price:amount" content="{e(price)}"><meta property="product:price:currency" content="{e(store.currency)}">'
        f'<meta name="twitter:card" content="{"summary_large_image" if image else "summary"}"><meta name="twitter:title" content="{e(title)}">'
        f'<link rel="canonical" href="{e(target)}"><script type="application/ld+json">{json_for_script(ld)}</script></head>'
        f'<body><script>location.replace({json_for_script(target)})</script><a href="{e(target)}">View {e(product.name)}</a></body></html>'
    )
    return HTMLResponse(html, headers={"Cache-Control": "public, max-age=300"})
