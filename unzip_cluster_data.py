#!/usr/bin/env python3
"""
批量解压缩指定目录（及其子目录）下的 .gz 文件。
解压后默认会删除原 .gz 文件以节省空间。

用法:
    python unzip_cluster_data.py
    python unzip_cluster_data.py --source-dir /Volumes/KIOXIA/database/data/cluster
    python unzip_cluster_data.py --keep  # 保留原始 .gz 文件
"""

import argparse
import gzip
import shutil
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed


def decompress_file(gz_path: Path, delete_original: bool = True) -> str:
    if not gz_path.name.endswith(".gz"):
        return f"跳过 (非 .gz 文件): {gz_path.name}"
    
    # 移除 .gz 后缀作为解压后的目标文件名
    out_path = gz_path.with_name(gz_path.name[:-3])
    
    if out_path.exists():
        return f"跳过 (已解压存在): {out_path.name}"
    
    try:
        # 进行流式解压
        with gzip.open(gz_path, 'rb') as f_in:
            with out_path.open('wb') as f_out:
                shutil.copyfileobj(f_in, f_out)
                
        # 解压成功后如果设置了不保留，则删除原压缩包
        if delete_original:
            gz_path.unlink()
            
        return f"解压成功: {gz_path.name} -> {out_path.name}"
    except Exception as e:
        if out_path.exists():
            out_path.unlink()  # 发生错误时清理可能只写了一半的残缺文件
        return f"失败 ({gz_path.name}): {e}"


def main():
    parser = argparse.ArgumentParser(description="批量并行解压目录下的 .gz 文件")
    parser.add_argument(
        "--source-dir", 
        type=Path, 
        default=Path("/Volumes/KIOXIA/database/data/cluster"),
        help="要扫描并解压的根目录"
    )
    parser.add_argument(
        "--keep", 
        action="store_true", 
        help="保留原始 .gz 文件（默认不保留，以节省硬盘空间）"
    )
    parser.add_argument(
        "--workers", 
        type=int, 
        default=4, 
        help="并行解压的线程数量，默认 4"
    )
    
    args = parser.parse_args()
    source_dir = args.source_dir
    
    if not source_dir.is_dir():
        print(f"错误: 目录不存在或不是文件夹 {source_dir}")
        return

    print(f"开始扫描目录: {source_dir}")
    gz_files = list(source_dir.rglob("*.gz"))
    
    if not gz_files:
        print("未找到任何 .gz 文件。")
        return
        
    print(f"找到 {len(gz_files)} 个 .gz 文件，开始并行解压...")
    
    success_count = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(decompress_file, p, not args.keep): p for p in gz_files}
        
        for i, future in enumerate(as_completed(futures), 1):
            result = future.result()
            print(f"[{i}/{len(gz_files)}] {result}")
            if result.startswith("解压成功"):
                success_count += 1
                
    print(f"全部完成！共成功解压 {success_count} 个文件。")


if __name__ == "__main__":
    main()
