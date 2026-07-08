import os
from pathlib import Path
from dataclasses import dataclass

@dataclass(frozen=True)
class MovePlan:
    source: Path
    destination: Path

product_dir = Path("G:/data/mms/mms2/fpi/brst/l2/des-moms").resolve()
source = product_dir / "2019" / "05" / "mms2_fpi_brst_l2_des-moms_20190502151023_v3.4.0.cdf"
year_str = "2019"
month_str = "05"
day_str = "02"

destination = product_dir / year_str / month_str / day_str / source.name
print(f"source: {source}")
print(f"destination: {destination}")
print(f"equal? {source == destination}")

