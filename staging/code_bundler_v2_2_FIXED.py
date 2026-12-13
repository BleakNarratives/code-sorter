import os
import logging
from datetime import datetime

# --- CONFIGURATION: SCAN PATHS ---
# Add or remove any directory path here. The script will recursively scan all of them.
# NOTE: Paths are based on standard Android internal storage access in Termux.
SCAN_PATHS = {
    # 1. Your Main Project Folder (Corrected structure)
    "PROJECT_CORE": '/storage/68CC-9ED6/BleakDev/ModMind - EquiNex',
    
    # 2. External Notes/Meeting Folder (You can customize this)
    "BLUE_SKY_MEETINGS": '/storage/68CC-9ED6/BleakDev/Blue Sky Meetings',

    # 3. Downloads Folder (Standard Termux/Android Path)
    "DOWNLOADS": '/storage/emulated/0/Download',
    
    # 4. BasicNote App Data Folder (You may need to update 'com.basicnote' 
    #    after running 'pm list packages' in Step 3.)
    "BASIC_NOTE_DATA": '/storage/emulated/0/Android/data/com.basicnote/files',
}

# List of file extensions the FTC should capture and bundle
FILE_TYPES_TO_BUNDLE = ('.py', '.ts', '.tsx', '.js', '.json', '.env', '.md', '.css', '.txt')

# Define the output file name and path
TIMESTAMP = datetime.now().strftime('%Y%m%d_%H%M%S')
OUTPUT_FILE = os.path.join(os.path.dirname(SCAN_PATHS["PROJECT_CORE"]), f"ModMind_Code_Bundle_FTC_V2_{TIMESTAMP}.txt")

# Setup Logging
logging.basicConfig(level=logging.INFO, format='%(message)s')
logger = logging.getLogger()

def create_code_bundle():
    """Scans all configured paths, concatenates all relevant code into one file."""
    
    bundled_files_count = 0
    print(f"\n--- FTC V2.0 Multi-Path Code Bundler Starting ---")
    
    with open(OUTPUT_FILE, 'w', encoding='utf-8') as outfile:
        
        for name, root_path in SCAN_PATHS.items():
            
            if not os.path.isdir(root_path):
                logger.warning(f"⚠️ SKIPPING {name}: Directory not found at {root_path}")
                continue

            print(f"\n--- Scanning {name} ({os.path.basename(root_path)}) ---")
            
            # os.walk iterates through the directory structure recursively
            for root, dirs, files in os.walk(root_path):
                
                # Skip massive/irrelevant directories
                dirs[:] = [d for d in dirs if d not in ['.git', 'node_modules', 'dist', 'cache', 'temp']]
                
                for file_name in files:
                    file_ext = os.path.splitext(file_name)[1].lower()
                    
                    if file_ext in FILE_TYPES_TO_BUNDLE or file_name.lower() in FILE_TYPES_TO_BUNDLE:
                        file_path = os.path.join(root, file_name)
                        relative_path = os.path.relpath(file_path, root_path)
                        
                        # Write a clear markdown header to separate the files
                        header = f"\n\n### FILE: [{name}] {relative_path}\n"
                        outfile.write(header)
                        outfile.write("```\n")
                        
                        try:
                            with open(file_path, 'r', encoding='utf-8') as infile:
                                content = infile.read()
                            
                            outfile.write(content)
                            
                            outfile.write("\n```\n")
                            
                            print(f"✅ Bundled: [{name}] {file_name}")
                            bundled_files_count += 1
                            
                        except Exception as e:
                            error_msg = f"ERROR: Skipped {file_name} (Unable to decode/read file)."
                            outfile.write(f"\n[FTC ERROR: {error_msg}]\n")


    print(f"\n--- FTC V2.0 Code Bundler Complete ---")
    print(f"✅ Total Files Bundled: {bundled_files_count}")
    print(f"OUTPUT FILE READY: {os.path.basename(OUTPUT_FILE)}")


if __name__ == "__main__":
    create_code_bundle()

