import time
import io
import os
import pickle
from datetime import datetime, timedelta
from playwright.sync_api import Playwright, sync_playwright
from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload

# =========================================================================
# CONFIGURATION & CREDENTIALS (FROM ENVIRONMENT VARIABLES)
# =========================================================================
FIVE9_USER = os.environ.get("FIVE9_USER", "")
FIVE9_PASS = os.environ.get("FIVE9_PASS", "")
HEADLESS = os.environ.get("HEADLESS_MODE", "false").lower() == "true"

DRIVE_FOLDER_ID = "18wGQo88AkkRNSWcFCBMtCNZEQph12jW3"
CLIENT_SECRET_FILE = "client_secret.json"
DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive"]

# =========================================================================
# 1. GOOGLE DRIVE SETUP & LOGIC (OAUTH)
# =========================================================================
def get_drive_service():
    creds = None
    if os.path.exists("token.pickle"):
        with open("token.pickle", "rb") as token:
            creds = pickle.load(token)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(CLIENT_SECRET_FILE, DRIVE_SCOPES)
            creds = flow.run_local_server(port=0)

        with open("token.pickle", "wb") as token:
            pickle.dump(creds, token)

    return build("drive", "v3", credentials=creds)

def get_week_folder_name(date_obj):
    days_since_monday = date_obj.weekday() 
    monday = date_obj - timedelta(days=days_since_monday)
    friday = monday + timedelta(days=4)
    return f"{monday.month}/{monday.day}-{friday.month}/{friday.day}"

def get_or_create_subfolder(service, parent_id, folder_name):
    query = f"'{parent_id}' in parents and name='{folder_name}' and mimeType='application/vnd.google-apps.folder' and trashed=false"
    results = service.files().list(q=query, spaces='drive', fields='files(id, name)').execute()
    items = results.get('files', [])
    
    if not items:
        print(f"📁 Creating new folder: {folder_name}")
        file_metadata = {
            'name': folder_name,
            'mimeType': 'application/vnd.google-apps.folder',
            'parents': [parent_id]
        }
        folder = service.files().create(body=file_metadata, fields='id').execute()
        return folder.get('id')
    else:
        return items[0].get('id')

def get_existing_files(service, folder_id):
    existing_files = set()
    page_token = None
    
    while True:
        query = f"'{folder_id}' in parents and trashed=false"
        results = service.files().list(q=query, spaces='drive', fields='nextPageToken, files(name)', pageToken=page_token).execute()
        
        for item in results.get('files', []):
            existing_files.add(item.get('name'))
            
        page_token = results.get('nextPageToken', None)
        if page_token is None:
            break
            
    return existing_files

def upload_to_drive(service, file_name, audio_content, target_folder_id):
    file_metadata = {'name': file_name, 'parents': [target_folder_id]}
    media = MediaIoBaseUpload(io.BytesIO(audio_content), mimetype='audio/wav', resumable=True)
    file = service.files().create(body=file_metadata, media_body=media, fields='id').execute()
    return file.get('id')

# =========================================================================
# 2. FIVE9 AUTOMATION
# =========================================================================
def run(playwright: Playwright) -> None:
    if not FIVE9_USER or not FIVE9_PASS:
        raise ValueError("Missing Five9 credentials. Ensure FIVE9_USER and FIVE9_PASS environment variables are set.")

    drive_service = get_drive_service()
    print("☁️ Connected to Google Drive (OAuth active).")

    browser = playwright.chromium.launch(headless=HEADLESS)
    context = browser.new_context(accept_downloads=True)
    page = context.new_page()
    
    # --- LOGIN ---
    page.goto("https://login.five9.com/")
    page.get_by_role("textbox", name="Username").click()
    page.get_by_role("textbox", name="Username").fill(FIVE9_USER)
    page.get_by_role("textbox", name="Password").click()
    page.get_by_role("textbox", name="Password").fill(FIVE9_PASS)
    page.get_by_role("textbox", name="Password").press("Enter")
    page.get_by_role("button", name="Log In").click()
    page.wait_for_load_state("networkidle")
    
    # --- LOAD REPORT ---
    page.goto("https://us8.five9.com/reporting/runReport.jsp?Id=_7012&type=CustomReports")
    page.wait_for_load_state("networkidle")
    
    # --- SET DATES & PREPARE FOLDER ---
    today = datetime.today()
    start_str = today.strftime("%m/%d/%Y 12:00 AM")
    end_str = today.strftime("%m/%d/%Y 11:59 PM")
    
    print(f"🗓️ Setting date range: {start_str} to {end_str}")
    page.locator("input:right-of(:text('Start:'))").first.fill(start_str)
    page.locator("input:right-of(:text('End:'))").first.fill(end_str)
    page.locator("text='Run Report'").first.click()
    
    week_folder_name = get_week_folder_name(today)
    print(f"📂 Target folder for today is: {week_folder_name}")
    target_drive_folder_id = get_or_create_subfolder(drive_service, DRIVE_FOLDER_ID, week_folder_name)
    
    # --- DUPLICATE CHECK PREP ---
    print("🔍 Checking Google Drive for existing files...")
    already_uploaded = get_existing_files(drive_service, target_drive_folder_id)
    print(f"Found {len(already_uploaded)} files already in this folder.")
    
    print("⏳ Waiting for report to generate...")
    time.sleep(10)
    
    # --- ROW-BY-ROW DOWNLOAD & UPLOAD ---
    report_frame = page.locator("#rw_generated_report_content").content_frame
    page_num = 1
    
    while True:
        print(f"📄 Processing Page {page_num}...")
        time.sleep(3) 
        
        rows = report_frame.locator("table tr")
        row_count = rows.count()
        
        for i in range(row_count):
            row = rows.nth(i)
            links = row.locator("a", has_text="(")
            link_count = links.count()
            
            if link_count > 0:
                cells = row.locator("td")
                call_id = cells.nth(1).inner_text().strip() if cells.count() > 1 else f"Unknown_{i}"
                
                for j in range(link_count):
                    try:
                        part_suffix = f"_{j+1}" if link_count > 1 else ""
                        file_name = f"{call_id}{part_suffix}.wav"
                        
                        if file_name in already_uploaded:
                            print(f"  ⏭️ Skipped {file_name} (Already in Drive)")
                            continue
                        
                        # Dismiss any overlay error dialogs before clicking
                        page.keyboard.press("Escape")
                        
                        target_link = links.nth(j)
                        target_link.scroll_into_view_if_needed()
                        
                        with page.expect_download(timeout=60000) as download_info:
                            # force=True bypasses click interception from popups
                            target_link.click(force=True)
                        download = download_info.value
                        
                        temp_path = download.path()
                        with open(temp_path, "rb") as f:
                            audio_bytes = f.read()
                        
                        upload_to_drive(drive_service, file_name, audio_bytes, target_drive_folder_id)
                        print(f"  ☁️ Uploaded {file_name} into {week_folder_name}!")
                        
                        already_uploaded.add(file_name) 
                        os.remove(temp_path)
                        
                    except Exception as e:
                        print(f"  ⚠️ Skipped a link for Call ID {call_id}. ERROR: {e}")
                        # Clear lingering error modals so the next link isn't blocked
                        page.keyboard.press("Escape")
                        time.sleep(1)
                
        # --- ROBUST NEXT PAGE LOCATOR ---
        next_btn = None
        selectors = [
            "input[value*='Next']",
            "input[name*='next' i]",
            "button:has-text('Next')",
            "a:has-text('Next')",
            "input[value*='»']"
        ]
        
        for sel in selectors:
            candidate = report_frame.locator(sel).first
            if candidate.count() > 0 and candidate.is_visible():
                next_btn = candidate
                break
                
        if not next_btn:
            for sel in selectors:
                candidate = page.locator(sel).first
                if candidate.count() > 0 and candidate.is_visible():
                    next_btn = candidate
                    break
        
        if next_btn and next_btn.is_enabled():
            print(f"➡️ Found Next button! Clicking to Page {page_num + 1}...")
            next_btn.scroll_into_view_if_needed()
            next_btn.click(force=True)
            page_num += 1
            print("⏳ Waiting for new page to render...")
            time.sleep(7) 
        else:
            print("🛑 No active Next button found. Report processing complete!")
            break

    context.close()
    browser.close()

if __name__ == "__main__":
    with sync_playwright() as playwright:
        run(playwright)