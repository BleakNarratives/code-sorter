#!/usr/bin/env python3

# SYMANTAX LOOSIES SORTER - (AI Contrib: Gemini)
# Goal: Aggressively sort and delete unnecessary files from the designated clutter path.
# Enforces: Anti-Bloat Principle & Unspiring Cleaning Protocol.
import os
import shutil
from pathlib import Path

ROOT_PATH = Path('/storage/emulated/0/root_2025')
LOOSIES_PATH = ROOT_PATH / 'loosies'
FIX_ERROR_PATH = ROOT_PATH / 'fix_error'

# --- 1. MAPPING AND TARGETS ---
# Define the target folders for organization.
TARGET_MAP = {
    '.py': 'agents_and_scripts',
    '.txt': 'documentation_and_notes',
    '.md': 'documentation_and_notes',
    '.json': 'config_and_data',
    '.zip': 'code_bundles',
    '.log': 'logs_and_temp',
    '.html': 'web_ui_files',
    '.css': 'web_ui_files',
    '.tsx': 'web_ui_files',
}


# --- 2. DELETION CRITERIA (Bash It Gone Logic) ---
# Files matching these conditions are immediately DELETED (The "Toss as we move" Rule).
def should_be_deleted(file_path: Path) -> bool:
    """Returns True if the file meets the aggressive deletion criteria."""

    # Empty or near-empty files (less than 5 bytes, covers many placeholders)
    if file_path.stat().st_size < 5:
        return True

    # Known temporary or old log files (Unspiring Cleaning target)
    if file_path.suffix == '.log' or file_path.name.startswith('dumpstate-'):
        return True

    # Simple placeholder files often created during incomplete tests
    if 'test.txt' in file_path.name or 'code_0.txt' in file_path.name:
        return True

    return False


# --- 3. EXECUTION ---
def run_loosies_sorter():
    """Iterates through loosies, sorts, or deletes."""
    if not LOOSIES_PATH.is_dir():
        print(f"[{LOOSIES_PATH.name}] Folder not found. Creating...")
        LOOSIES_PATH.mkdir(exist_ok=True)
        return

    sorted_count = 0
    deleted_count = 0

    print(f"Starting Unspiring Cleaning in: {LOOSIES_PATH}")

    for item in LOOSIES_PATH.iterdir():
        if item.is_file():

            # CHECK 1: AGGRESSIVE DELETION
            if should_be_deleted(item):
                os.remove(item)
                print(f"[DELETED] -> {item.name} (Tossed by size/type rule.)")
                deleted_count += 1
                continue

            # CHECK 2: SORTING
            suffix = item.suffix.lower()
            if suffix in TARGET_MAP:
                target_dir_name = TARGET_MAP[suffix]
                target_dir = ROOT_PATH / target_dir_name
                target_dir.mkdir(exist_ok=True)  # Ensure target exists

                try:
                    shutil.move(str(item), str(target_dir / item.name))
                    print(f"[SORTED] -> {item.name} -> {target_dir_name}/")
                    sorted_count += 1
                except shutil.Error:
                    # Handle case where file already exists in target
                    print(f"[SKIP] -> {item.name} (Destination conflict, moving to {FIX_ERROR_PATH.name}/)")
                    FIX_ERROR_PATH.mkdir(exist_ok=True)
                    shutil.move(str(item), str(FIX_ERROR_PATH / item.name))
            else:
                # If file type is unrecognized, move it to the Fix_Error review queue
                FIX_ERROR_PATH.mkdir(exist_ok=True)
                shutil.move(str(item), str(FIX_ERROR_PATH / item.name))
                print(f"[UNRECOGNIZED] -> {item.name} (Moved to {FIX_ERROR_PATH.name}/ for review.)")

    print(f"\nCLEANING COMPLETE: Sorted {sorted_count}, Deleted {deleted_count} files.")
    # The output of this function feeds the M4 Disorder Index Score.


if __name__ == "__main__":
    run_loosies_sorter()
