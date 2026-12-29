"""
Extractor for Norway's weekly export of farmed salmon (SSB / Statistics Norway).

Source: SSB StatBank table 03024 "Eksport av oppalen laks, etter varegruppe,
statistikkvariabel og uke", PxWeb JSON API
    https://data.ssb.no/api/v0/no/table/03024
Product groups: 01 fresh farmed salmon (fersk oppalen laks, HS 0302.14),
                02 frozen farmed salmon (frosen oppalen laks, HS 0303.13).
Variables: Vekt (export weight, tonnes, product weight) and Kilopris (export
price, NOK/kg, FOB).  Weekly from 2000 week 1.

Output (wide, one row per week):
    NO_SALMON_EXPORT_WEEKLY.csv
        date                 ISO week end date (Sunday)
        year                 ISO year
        week                 ISO week as a string category ("W01".."W53")
        fresh_volume_t, fresh_price_nok_kg
        frozen_volume_t, frozen_price_nok_kg
        total_volume_t       fresh + frozen
        total_price_nok_kg   volume-weighted average of fresh and frozen

Publication: every Wednesday for the week ending the previous Sunday (lag ~3
days). Recent weeks are revised when the monthly trade statistics are final.

Usage:
    python extractors/no_salmon_export_weekly.py --csv-only   # fetch + save CSV only
    python extractors/no_salmon_export_weekly.py              # pipeline entry (CSV + offline_io hook)
"""
import logging
import sys
from datetime import date
from pathlib import Path

import pandas as pd
import requests

from import_utils import save_dataset

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)


class NorwaySalmonExportWeeklyExtractor:
    """Weekly fresh/frozen farmed salmon export volume and price from SSB 03024."""

    API_URL = "https://data.ssb.no/api/v0/no/table/03024"
    FILENAME = "NO_SALMON_EXPORT_WEEKLY.csv"
    PRODUCTS = {"01": "fresh", "02": "frozen"}
    METRICS = {"Vekt": "volume_t", "Kilopris": "price_nok_kg"}

    def __init__(self):
        self.session = requests.Session()

    def fetch_data(self) -> pd.DataFrame:
        query = {
            "query": [
                {"code": "VareGrupper2", "selection": {"filter": "item", "values": list(self.PRODUCTS)}},
                {"code": "ContentsCode", "selection": {"filter": "item", "values": list(self.METRICS)}},
                {"code": "Tid", "selection": {"filter": "all", "values": ["*"]}},
            ],
            "response": {"format": "json-stat2"},
        }
        logger.info("Fetching SSB table 03024 (weekly farmed salmon exports)")
        r = self.session.post(self.API_URL, json=query, timeout=(30, 120))
        r.raise_for_status()
        js = r.json()

        dims = js["id"]
        sizes = js["size"]
        cats = []
        for d in dims:
            idx = js["dimension"][d]["category"]["index"]
            order = sorted(idx, key=idx.get) if isinstance(idx, dict) else list(idx)
            cats.append(order)
        values = js["value"]

        # json-stat2: row-major over dims in js["id"] order
        rows = []
        n = 1
        for s in sizes:
            n *= s
        strides = []
        acc = 1
        for s in reversed(sizes):
            strides.insert(0, acc)
            acc *= s
        for flat in range(n):
            labels = {d: cats[i][(flat // strides[i]) % sizes[i]] for i, d in enumerate(dims)}
            rows.append({"product": labels["VareGrupper2"], "metric": labels["ContentsCode"],
                         "period": labels["Tid"], "value": values[flat]})
        long = pd.DataFrame(rows)
        long["col"] = long["product"].map(self.PRODUCTS) + "_" + long["metric"].map(self.METRICS)
        wide = long.pivot(index="period", columns="col", values="value").reset_index()

        wide["year"] = wide["period"].str[:4].astype(int)
        wk = wide["period"].str[5:].astype(int)
        wide["week"] = "W" + wk.astype(str).str.zfill(2)
        wide["date"] = [pd.Timestamp(date.fromisocalendar(y, w, 7)) for y, w in zip(wide["year"], wk)]

        for c in ["fresh_volume_t", "fresh_price_nok_kg", "frozen_volume_t", "frozen_price_nok_kg"]:
            wide[c] = pd.to_numeric(wide[c], errors="coerce")
        wide["total_volume_t"] = wide["fresh_volume_t"].fillna(0) + wide["frozen_volume_t"].fillna(0)
        value_nok = (wide["fresh_volume_t"].fillna(0) * wide["fresh_price_nok_kg"].fillna(0)
                     + wide["frozen_volume_t"].fillna(0) * wide["frozen_price_nok_kg"].fillna(0))
        wide["total_price_nok_kg"] = (value_nok / wide["total_volume_t"]).where(wide["total_volume_t"] > 0)
        wide.loc[wide["fresh_volume_t"].isna() & wide["frozen_volume_t"].isna(), "total_volume_t"] = pd.NA

        df = wide[["date", "year", "week", "fresh_volume_t", "fresh_price_nok_kg", "frozen_volume_t",
                   "frozen_price_nok_kg", "total_volume_t", "total_price_nok_kg"]]
        df = df.dropna(subset=["fresh_volume_t", "frozen_volume_t"], how="all")
        df = df.sort_values("date").reset_index(drop=True)
        for c in ["fresh_price_nok_kg", "frozen_price_nok_kg", "total_price_nok_kg"]:
            df[c] = df[c].round(2)
        logger.info(f"Fetched {len(df)} weeks, {df['date'].min().date()} to {df['date'].max().date()}")
        return df

    def save_to_csv(self, df: pd.DataFrame):
        out = df.copy()
        out["date"] = out["date"].dt.strftime("%Y-%m-%d")
        path = save_dataset(out, self.FILENAME, index=False)
        logger.info(f"Saved {len(out)} rows to {path}")

    def extract(self) -> pd.DataFrame:
        df = self.fetch_data()
        self.save_to_csv(df)
        return df


def run():
    """Fetch, save CSV and pass the series to the offline_io hook (pipeline entry point)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from offline_io import track_run, record_series  # noqa: E402

    with track_run("no_salmon_export_weekly") as stats:
        df = NorwaySalmonExportWeeklyExtractor().extract()
        for product in ["fresh", "frozen", "total"]:
            for metric in ["volume_t", "price_nok_kg"]:
                col = f"{product}_{metric}"
                db = df.assign(date=df["date"].dt.date, value=pd.to_numeric(df[col], errors="coerce"))
                db = db.dropna(subset=["value"])
                db["dims"] = [{"product": product, "metric": metric, "week": w} for w in db["week"]]
                res = record_series(db[["date", "value", "dims"]], series_id="NO_SALMON_EXPORT_WEEKLY",
                                    run_id=stats["run_id"])
                stats["rows_written"] += res.rows_written
                stats["rows_added"] += res.rows_added
                stats["rows_revised"] += res.rows_revised
        return df


if __name__ == "__main__":
    if "--csv-only" in sys.argv:
        NorwaySalmonExportWeeklyExtractor().extract()
    else:
        run()
