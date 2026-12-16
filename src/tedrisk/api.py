"""Read-only HTTP API over the serving store built by scripts/m7_build_store.py.

Run: uvicorn tedrisk.api:app --app-dir src
The store folder is `data/serving`, or the TEDRISK_STORE environment variable.
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Annotated

import pandas as pd
from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse

from tedrisk.cpv import DIVISIONS

CAVEAT = (
    "Risk indicators computed from published EU notices. They are not findings or accusations "
    "about any buyer or company."
)
NOTICE_URL = "https://ted.europa.eu/en/notice/-/detail/{}"
SOURCE = "Source: TED (Tenders Electronic Daily), Publications Office of the European Union."
TABLES = [
    "countries", "categories", "top_suppliers", "buyers", "buyer_categories", "segments",
    "opportunities", "tender_lots",
]  # fmt: skip


class Store:
    def __init__(self, folder: Path):
        self.meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
        for name in TABLES:
            setattr(self, name, pd.read_parquet(folder / f"{name}.parquet"))


@lru_cache(maxsize=1)
def get_store() -> Store:
    default = Path(__file__).resolve().parents[2] / "data" / "serving"
    return Store(Path(os.environ.get("TEDRISK_STORE", default)))


Data = Annotated[Store, Depends(get_store)]
Country = Annotated[str, Query(pattern="^[A-Z]{3}$")]
Limit = Annotated[int, Query(ge=1, le=100)]

app = FastAPI(title="Procurement competition and risk indicators", description=CAVEAT)
app.add_middleware(
    CORSMiddleware,
    allow_origins=os.environ.get("TEDRISK_ORIGINS", "http://localhost:5173").split(","),
    allow_methods=["GET"],
)


def records(df: pd.DataFrame) -> list[dict]:
    """Rows as plain JSON values (NaN becomes null, arrays become lists)."""
    return json.loads(df.to_json(orient="records", double_precision=4, force_ascii=False))


def check_country(store: Store, country: str) -> str:
    if country not in store.meta["countries"]:
        raise HTTPException(404, f"Country must be one of {store.meta['countries']}")
    return country


def page(df: pd.DataFrame, limit: int, offset: int) -> dict:
    return {"total": len(df), "items": records(df.iloc[offset : offset + limit])}


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse("/docs")


@app.get("/health")
def health(store: Data) -> dict:
    """Fails if the store cannot be loaded; reports how fresh the data is."""
    return {"status": "ok", "data_to": store.meta.get("data_to")}


@app.get("/meta")
def meta(store: Data) -> dict:
    return {**store.meta, "caveat": CAVEAT, "source": SOURCE, "categories": DIVISIONS}


@app.get("/countries")
def countries(store: Data) -> list[dict]:
    return records(store.countries)


@app.get("/categories")
def categories(store: Data, country: Country) -> list[dict]:
    df = store.categories[store.categories["country"] == check_country(store, country)]
    return records(df.sort_values("n", ascending=False))


@app.get("/suppliers")
def suppliers(store: Data, country: Country, cpv2: str) -> dict:
    """Largest company suppliers in a market. Names without a company legal form are not shown."""
    check_country(store, country)
    t = store.top_suppliers
    df = t[(t["country"] == country) & (t["cpv2"] == cpv2)]
    return {"items": records(df[["name", "notices", "buyers"]])}


@app.get("/buyers")
def buyers(
    store: Data,
    country: Country,
    q: str = "",
    limit: Limit = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    df = store.buyers[store.buyers["country"] == check_country(store, country)]
    if q:
        df = df[df["buyer_name"].str.contains(q, case=False, regex=False, na=False)]
    return page(df.sort_values("n", ascending=False), limit, offset)


@app.get("/buyers/{buyer_hash}")
def buyer(store: Data, buyer_hash: str) -> dict:
    head = store.buyers[store.buyers["buyer_hash"] == buyer_hash]
    if head.empty:
        raise HTTPException(404, "No buyer with enough published lots under this id")
    rows = store.buyer_categories[store.buyer_categories["buyer_hash"] == buyer_hash]
    items = records(rows.drop(columns=["country", "buyer_name", "buyer_hash"]))
    for item in items:
        item["examples"] = [NOTICE_URL.format(p) for p in item["examples"] or []]
    return {**records(head)[0], "by_category": items, "caveat": CAVEAT}


@app.get("/segments")
def segments(store: Data, country: Country, cpv3: str | None = None, cpv2: str | None = None):
    df = store.segments[store.segments["country"] == check_country(store, country)]
    if cpv3:
        df = df[df["cpv3"] == cpv3]
    elif cpv2:
        df = df[(df["level"] == "country x cpv2") & (df["cpv2"] == cpv2)]
    else:
        df = df[df["level"] == "country x cpv2"]
    return records(df.sort_values("lots", ascending=False).head(200))


@app.get("/opportunities")
def opportunities(
    store: Data,
    country: Country,
    cpv2: str | None = None,
    region: str | None = None,
    sort: Annotated[str, Query(pattern="^(probability|past|deadline)$")] = "probability",
    limit: Limit = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    """Open tenders; a high value means little competition is expected."""
    df = store.opportunities[store.opportunities["country"] == check_country(store, country)]
    if cpv2:
        df = df[df["cpv2"] == cpv2]
    if region:
        df = df[df["region"].str.startswith(region.upper(), na=False)]
    column, ascending = {
        "probability": ("probability", False),
        "past": ("single_share", False),
        "deadline": ("first_deadline", True),
    }[sort]
    # calibrated probabilities come in steps, so ties are broken by the past single-bid share
    df = df.sort_values(
        [column, "single_share", "publication_number"], ascending=[ascending, False, True]
    )
    out = page(df, limit, offset)
    for item in out["items"]:
        item["url"] = NOTICE_URL.format(item["publication_number"])
    return out


@app.get("/tenders/{publication_number}")
def tender(store: Data, publication_number: str) -> dict:
    """Tender checker: estimate, main factors and past competition for one open tender."""
    head = store.opportunities[store.opportunities["publication_number"] == publication_number]
    if head.empty:
        raise HTTPException(
            404,
            "No estimate for this notice. Estimates exist only for open or restricted tenders "
            "of the covered countries that were still open when the data was built.",
        )
    lots = records(
        store.tender_lots[store.tender_lots["publication_number"] == publication_number]
        .sort_values("probability", ascending=False)
        .head(100)
    )
    for lot in lots:
        lot["drivers"] = json.loads(lot["drivers"])
    return {
        **records(head)[0],
        "url": NOTICE_URL.format(publication_number),
        "lots_detail": lots,
        "about_the_estimate": "Probability that a lot receives exactly one tender, given at "
        "least one. The factors are associations in past data, not causes.",
        "model_test": store.meta["model"],
        "caveat": CAVEAT,
    }
