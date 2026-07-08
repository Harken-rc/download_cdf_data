import sys
import os
import re
from pathlib import Path
from datetime import datetime

FILENAME_DATE_RE = re.compile(
    r"_(?P<date>\d{8})\d{0,6}_.*\.cdf(?:\.gz)?$",
    re.IGNORECASE,
)

def parse_filename_date(filename: str) -> datetime | None:
    match = FILENAME_DATE_RE.search(filename)
    if match is None:
        return None
    try:
        return datetime.strptime(match.group("date"), "%Y%m%d")
    except ValueError:
        return None

def main():
    print(f"=== MMS 脚本诊断工具 ===")
    print(f"Python 版本: {sys.version}")
    
    if os.name == "nt":
        product_dir = Path(r"G:\data\mms\mms2\fpi\brst\l2\des-moms")
    else:
        product_dir = Path("/mnt/g/data/mms/mms2/fpi/brst/l2/des-moms")
        
    product_dir = product_dir.expanduser().resolve()
    print(f"产品目录: {product_dir}")
    print(f"目录是否存在: {product_dir.is_dir()}")
    
    if not product_dir.is_dir():
        print("错误：无法访问产品目录！")
        return

    print("\n--- 开始扫描（最多显示前20个找到的 CDF 文件） ---")
    
    found_count = 0
    skipped_bad_name = 0
    already_in_place = 0
    conflicts = 0

    for source in product_dir.rglob("*"):
        if not source.is_file():
            continue
            
        name_lower = source.name.lower()
        if not (name_lower.endswith(".cdf") or name_lower.endswith(".cdf.gz")):
            continue

        file_date = parse_filename_date(source.name)
        if file_date is None:
            if skipped_bad_name < 5:
                print(f"[跳过] 无法识别的文件名格式: {source.name}")
            skipped_bad_name += 1
            continue

        year_str = f"{file_date.year:04d}"
        month_str = f"{file_date.month:02d}"
        day_str = f"{file_date.day:02d}"
        
        destination = product_dir / year_str / month_str / day_str / source.name
        
        is_same = (source == destination)
        dest_exists = destination.exists()
        
        if is_same:
            already_in_place += 1
        elif dest_exists:
            conflicts += 1
            
        if found_count < 20:
            print(f"\n文件 {found_count + 1}:")
            print(f"  当前路径: {source}")
            print(f"  文件名:   {source.name}")
            print(f"  解析日期: {file_date.strftime('%Y-%m-%d')}")
            print(f"  目标路径: {destination}")
            print(f"  是否与当前路径完全一致? {is_same}")
            print(f"  目标路径是否已存在其他文件? {dest_exists}")
            
        found_count += 1

    print("\n--- 扫描统计摘要 ---")
    print(f"总计找到有效 CDF 文件: {found_count}")
    print(f"无法解析日期的文件数: {skipped_bad_name}")
    print(f"被判定为【已在目标位置】的数量: {already_in_place}")
    print(f"被判定为【目标已存在（冲突）】的数量: {conflicts}")
    
    print("\n请将上述输出结果复制发给我，以便我们分析原因！")

if __name__ == "__main__":
    main()
