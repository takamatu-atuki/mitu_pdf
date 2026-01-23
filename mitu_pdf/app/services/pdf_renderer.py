from playwright.sync_api import sync_playwright

def render_pdf_from_url(url: str, output_path: str) -> str:
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.goto(url, wait_until="networkidle")

        page.pdf(
            path=output_path,
            format="A4",
            print_background=True,
            margin={"top": "18mm", "right": "16mm", "bottom": "18mm", "left": "16mm"},
        )

        browser.close()
    return output_path


