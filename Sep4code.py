import pandas as pd
import csv
import logging
import time
import re
from pathlib import Path

from tqdm import tqdm

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import (
    TimeoutException,
    WebDriverException,
    NoSuchElementException,
    StaleElementReferenceException
)

from bs4 import BeautifulSoup


# ============================================================
# 1. INPUT DATA
# ============================================================

FILE_PATH = "northern_ohio_mdls_Sep1.csv"

df = pd.read_csv(FILE_PATH)

print("Input shape:", df.shape)
print("Input columns:")
print(df.columns.tolist())


# ============================================================
# 2. EXTRACT DOCKET NUMBER FROM member_case
# ============================================================

df["member_docket"] = (
    df["member_case"]
    .astype("string")
    .str.extract(r"^(\S+)", expand=False)
)

print()
print("Example extracted dockets:")
print(df[["member_case", "member_docket"]].head(10).to_string(index=False))


# Check for cases where extraction failed
missing_dockets = df["member_docket"].isna().sum()

print()
print(f"Rows with missing docket numbers: {missing_dockets:,}")

if missing_dockets > 0:
    print("\nExamples with missing docket numbers:")
    print(
        df.loc[
            df["member_docket"].isna(),
            ["mdl_number", "member_case"]
        ].head(20).to_string(index=False)
    )


# ============================================================
# 3. OUTPUT DIRECTORY
# ============================================================

OUTDIR = Path("ohnd_attorney_harvest")
OUTDIR.mkdir(exist_ok=True)

ATTORNEYS = OUTDIR / "attorneys.csv"
COVERAGE = OUTDIR / "coverage.csv"
ERRORS = OUTDIR / "errors.csv"
LOGFILE = OUTDIR / "scraper.log"

print()
print("Output directory:", OUTDIR.resolve())


# ============================================================
# 4. LOGGING
# ============================================================

logging.basicConfig(
    filename=LOGFILE,
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)

logging.info("Scraper started")
logging.info(f"Input file: {FILE_PATH}")
logging.info(f"Input rows: {len(df):,}")


# ============================================================
# 5. OUTPUT COLUMNS
# ============================================================

ATTORNEY_COLUMNS = [
    "mdl_number",
    "member_docket",
    "member_case",
    "attorney",
    "firm",
    "assigned_date",
    "attorney_terminated_date",
    "lead_attorney",
    "party",
    "party_role",
    "party_terminated_date"
]

COVERAGE_COLUMNS = [
    "mdl_number",
    "member_docket",
    "member_case",
    "num_attorney_party_records",
    "status"
]

ERROR_COLUMNS = [
    "mdl_number",
    "member_docket",
    "member_case",
    "error"
]


# ============================================================
# 6. CREATE OUTPUT FILES IF THEY DON'T EXIST
# ============================================================

if not ATTORNEYS.exists():
    pd.DataFrame(columns=ATTORNEY_COLUMNS).to_csv(
        ATTORNEYS,
        index=False
    )

if not COVERAGE.exists():
    pd.DataFrame(columns=COVERAGE_COLUMNS).to_csv(
        COVERAGE,
        index=False
    )

if not ERRORS.exists():
    pd.DataFrame(columns=ERROR_COLUMNS).to_csv(
        ERRORS,
        index=False
    )


# ============================================================
# 7. RESUME SUPPORT
# ============================================================

coverage_df = pd.read_csv(COVERAGE)

completed_dockets = set(
    coverage_df.loc[
        coverage_df["status"] == "success",
        "member_docket"
    ]
    .dropna()
    .astype(str)
)

print()
print(f"Already successfully completed: {len(completed_dockets):,}")

logging.info(
    f"Already successfully completed: {len(completed_dockets):,}"
)


# ============================================================
# 8. CREATE UNIQUE CASE LIST
# ============================================================

# Keep the first occurrence of each member docket.
# This preserves mdl_number and member_case from the first occurrence.

cases = (
    df[
        [
            "mdl_number",
            "member_docket",
            "member_case"
        ]
    ]
    .dropna(subset=["member_docket"])
    .drop_duplicates(subset=["member_docket"])
    .reset_index(drop=True)
)

print(f"Unique member dockets: {len(cases):,}")

logging.info(
    f"Unique member dockets to consider: {len(cases):,}"
)


# ============================================================
# 9. SELENIUM SETUP
# ============================================================

options = Options()

# For Longleaf, this will generally be necessary because
# there is no normal desktop browser window.
options.add_argument("--headless=new")

options.add_argument("--no-sandbox")
options.add_argument("--disable-dev-shm-usage")
options.add_argument("--disable-gpu")

options.add_argument("--window-size=1920,1080")

driver = webdriver.Chrome(options=options)

wait = WebDriverWait(driver, 30)

BASE_URL = "https://ecf.ohnd.uscourts.gov/cgi-bin/iquery.pl"

print()
print("Chrome started.")
print("IMPORTANT: PACER/CM-ECF authentication must already be available")
print("for this browser session.")
print()


# ============================================================
# 10. HELPER: PARSE ATTORNEY TABLE
# ============================================================

def parse_attorney_page(html, mdl_number, member_docket, member_case):

    soup = BeautifulSoup(html, "html.parser")

    tables = soup.find_all("table")

    if len(tables) == 0:
        raise RuntimeError(
            "No tables found on Attorney page."
        )

    # The first table is the Attorney table.
    attorney_table = tables[0]

    records = []

    current_attorney = None
    current_firm = None
    current_assigned = None
    current_attorney_terminated = None
    current_lead = False

    for row in attorney_table.find_all("tr"):

        cells = row.find_all("td")

        if len(cells) != 3:
            continue

        attorney_cell = cells[0]
        party_cell = cells[2]

        # ----------------------------------------------------
        # NEW ATTORNEY
        # ----------------------------------------------------

        attorney_text = attorney_cell.get_text(
            "\n",
            strip=True
        )

        if attorney_text:

            lines = [
                line.strip()
                for line in attorney_text.split("\n")
                if line.strip()
            ]

            current_attorney = (
                lines[0]
                if len(lines) >= 1
                else None
            )

            current_firm = (
                lines[1]
                if len(lines) >= 2
                else None
            )

            match = re.search(
                r"Assigned:\s*(\d{2}/\d{2}/\d{4})",
                attorney_text,
                flags=re.IGNORECASE
            )

            current_assigned = (
                match.group(1)
                if match
                else None
            )

            match = re.search(
                r"TERMINATED:\s*(\d{2}/\d{2}/\d{4})",
                attorney_text,
                flags=re.IGNORECASE
            )

            current_attorney_terminated = (
                match.group(1)
                if match
                else None
            )

            current_lead = (
                "LEAD ATTORNEY"
                in attorney_text.upper()
            )

        # ----------------------------------------------------
        # PARTY
        # ----------------------------------------------------

        party_text = party_cell.get_text(
            "\n",
            strip=True
        )

        if not party_text:
            continue

        if current_attorney is None:
            continue

        party_lines = [
            line.strip()
            for line in party_text.split("\n")
            if line.strip()
        ]

        party_name = (
            party_lines[0]
            if party_lines
            else None
        )

        # Determine party role
        party_role = None

        if "(Plaintiff)" in party_text:
            party_role = "Plaintiff"

        elif "(Defendant)" in party_text:
            party_role = "Defendant"

        # Party termination date
        match = re.search(
            r"TERMINATED:\s*(\d{2}/\d{2}/\d{4})",
            party_text,
            flags=re.IGNORECASE
        )

        party_terminated = (
            match.group(1)
            if match
            else None
        )

        records.append({

            "mdl_number": mdl_number,

            "member_docket": member_docket,

            "member_case": member_case,

            "attorney": current_attorney,

            "firm": current_firm,

            "assigned_date": current_assigned,

            "attorney_terminated_date":
                current_attorney_terminated,

            "lead_attorney": current_lead,

            "party": party_name,

            "party_role": party_role,

            "party_terminated_date":
                party_terminated
        })

    return records


# ============================================================
# 11. HELPER: WAIT FOR RUN QUERY
# ============================================================

def wait_for_run_query():

    """
    Wait for the visible/enabled Run Query button.

    CM/ECF has a hidden 'Find This Case' button that is not
    necessarily interactable after the docket is recognized.
    The important transition is that Run Query becomes visible.
    """

    return wait.until(
        EC.element_to_be_clickable(
            (
                By.XPATH,
                "//input[@value='Run Query']"
                "[not(@style='display:none')]"
            )
        )
    )


# ============================================================
# 12. PROCESS ONE DOCKET
# ============================================================

def process_case(mdl_number, member_docket, member_case):

    logging.info(
        f"Starting {member_docket}"
    )

    # --------------------------------------------------------
    # Go to search page
    # --------------------------------------------------------

    driver.get(BASE_URL)

    time.sleep(3)

    # --------------------------------------------------------
    # Enter docket number
    # --------------------------------------------------------

    case_num = wait.until(
        EC.presence_of_element_located(
            (By.NAME, "case_num")
        )
    )

    case_num.clear()
    case_num.send_keys(member_docket)

    time.sleep(3)

    # --------------------------------------------------------
    # IMPORTANT:
    #
    # CM/ECF may recognize the case automatically.
    #
    # We therefore do NOT blindly click the hidden
    # "Find This Case" button.
    #
    # Instead, wait for the visible Run Query button.
    # --------------------------------------------------------

    run_query = wait_for_run_query()

    time.sleep(1)

    # --------------------------------------------------------
    # Run Query
    # --------------------------------------------------------

    run_query.click()

    time.sleep(4)

    # --------------------------------------------------------
    # Wait until Attorney link appears
    # --------------------------------------------------------

    attorney_link = wait.until(
        EC.element_to_be_clickable(
            (By.LINK_TEXT, "Attorney")
        )
    )

    time.sleep(1)

    attorney_link.click()

    time.sleep(4)

    # --------------------------------------------------------
    # Parse Attorney page
    # --------------------------------------------------------

    html = driver.page_source

    records = parse_attorney_page(
        html=html,
        mdl_number=mdl_number,
        member_docket=member_docket,
        member_case=member_case
    )

    logging.info(
        f"Success {member_docket}: "
        f"{len(records)} attorney-party records"
    )

    return records


# ============================================================
# 13. OPEN OUTPUT FILES
# ============================================================

attorney_file = open(
    ATTORNEYS,
    "a",
    newline="",
    encoding="utf-8"
)

coverage_file = open(
    COVERAGE,
    "a",
    newline="",
    encoding="utf-8"
)

error_file = open(
    ERRORS,
    "a",
    newline="",
    encoding="utf-8"
)


attorney_writer = csv.DictWriter(
    attorney_file,
    fieldnames=ATTORNEY_COLUMNS
)

coverage_writer = csv.DictWriter(
    coverage_file,
    fieldnames=COVERAGE_COLUMNS
)

error_writer = csv.DictWriter(
    error_file,
    fieldnames=ERROR_COLUMNS
)


# ============================================================
# 14. MAIN SCRAPER LOOP
# ============================================================

processed_this_run = 0
successful_this_run = 0
errors_this_run = 0


try:

    for row in tqdm(
        cases.itertuples(index=False),
        total=len(cases),
        desc="CM/ECF cases"
    ):

        mdl_number = row.mdl_number
        member_docket = str(row.member_docket)
        member_case = row.member_case

        # ----------------------------------------------------
        # RESUME
        # ----------------------------------------------------

        if member_docket in completed_dockets:
            continue

        print()
        print(
            f"Processing {member_docket}"
        )

        logging.info(
            f"Processing {member_docket}"
        )

        # ----------------------------------------------------
        # Try case
        # ----------------------------------------------------

        try:

            records = None

            # Retry a case a few times if Selenium encounters
            # a temporary failure.

            max_attempts = 3

            for attempt in range(1, max_attempts + 1):

                try:

                    records = process_case(
                        mdl_number=mdl_number,
                        member_docket=member_docket,
                        member_case=member_case
                    )

                    break

                except (
                    TimeoutException,
                    WebDriverException,
                    StaleElementReferenceException
                ) as e:

                    logging.warning(
                        f"{member_docket}: "
                        f"attempt {attempt}/{max_attempts} "
                        f"failed: {e}"
                    )

                    print(
                        f"  Attempt {attempt}/{max_attempts} "
                        f"failed."
                    )

                    if attempt < max_attempts:

                        wait_time = 10 * attempt

                        print(
                            f"  Waiting {wait_time}s "
                            f"before retry..."
                        )

                        time.sleep(wait_time)

                        # Return to search page before retrying
                        try:
                            driver.get(BASE_URL)
                            time.sleep(3)
                        except Exception:
                            pass

                    else:
                        raise

            # ------------------------------------------------
            # Write attorney records
            # ------------------------------------------------

            if records:

                attorney_writer.writerows(records)

            # ------------------------------------------------
            # Write SUCCESS coverage row
            # ------------------------------------------------

            coverage_writer.writerow({

                "mdl_number":
                    mdl_number,

                "member_docket":
                    member_docket,

                "member_case":
                    member_case,

                "num_attorney_party_records":
                    len(records),

                "status":
                    "success"
            })

            # ------------------------------------------------
            # Flush immediately
            # ------------------------------------------------

            attorney_file.flush()
            coverage_file.flush()
            error_file.flush()

            # Add to completed set
            completed_dockets.add(member_docket)

            successful_this_run += 1

            print(
                f"  SUCCESS: "
                f"{len(records)} attorney-party records"
            )

        except Exception as e:

            errors_this_run += 1

            error_message = str(e)

            print(
                f"  ERROR: {error_message}"
            )

            logging.exception(
                f"{member_docket} failed"
            )

            # ------------------------------------------------
            # Coverage error record
            # ------------------------------------------------

            coverage_writer.writerow({

                "mdl_number":
                    mdl_number,

                "member_docket":
                    member_docket,

                "member_case":
                    member_case,

                "num_attorney_party_records":
                    "",

                "status":
                    "error"
            })

            # ------------------------------------------------
            # Detailed error record
            # ------------------------------------------------

            error_writer.writerow({

                "mdl_number":
                    mdl_number,

                "member_docket":
                    member_docket,

                "member_case":
                    member_case,

                "error":
                    error_message
            })

            # ------------------------------------------------
            # IMPORTANT: flush immediately
            # ------------------------------------------------

            attorney_file.flush()
            coverage_file.flush()
            error_file.flush()

            # Give the site/browser a little recovery time
            time.sleep(10)

        finally:

            processed_this_run += 1

            # Small pause between cases
            time.sleep(3)


finally:

    # ========================================================
    # CLEANUP
    # ========================================================

    attorney_file.flush()
    coverage_file.flush()
    error_file.flush()

    attorney_file.close()
    coverage_file.close()
    error_file.close()

    try:
        driver.quit()
    except Exception:
        pass

    logging.info("Browser closed")
    logging.info(
        f"Processed this run: {processed_this_run}"
    )
    logging.info(
        f"Successful this run: {successful_this_run}"
    )
    logging.info(
        f"Errors this run: {errors_this_run}"
    )


# ============================================================
# 15. FINAL SUMMARY
# ============================================================

print()
print("=" * 60)
print("SCRAPER FINISHED")
print("=" * 60)

print(
    f"Processed this run:       {processed_this_run:,}"
)

print(
    f"Successful this run:      {successful_this_run:,}"
)

print(
    f"Errors this run:          {errors_this_run:,}"
)

print()
print("Output files:")
print(" ", ATTORNEYS)
print(" ", COVERAGE)
print(" ", ERRORS)
print(" ", LOGFILE)