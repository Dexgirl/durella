from fpdf import FPDF
pdf = FPDF(); pdf.add_page(); pdf.set_auto_page_break(True, 15)
pdf.set_font("Helvetica", "B", 15); pdf.cell(0, 10, "Acme Robotics, Inc. - Side Letter to SAFE", new_x="LMARGIN", new_y="NEXT")
pdf.set_font("Helvetica", "", 10.5)
body = """Investor: Idara Ventures (the "Major Investor")
Date of this letter: 20 November 2026
Instrument: SAFE (Post-Money Valuation Cap, USD 12,000,000), purchase amount USD 50,000

This side letter is entered into in connection with the SAFE between Acme Robotics, Inc. (the "Company") and the Investor.

1. Pro Rata Rights. The Company will offer the Investor the right to participate in the Company's Series A Preferred Stock financing on the same terms as other investors. The Investor must return the signed Pro Rata Participation Notice no later than 3 December 2026 at 17:00 WAT, after which the right lapses.

2. Conversion. The SAFE will convert at the initial closing of the Series A financing, which the Company expects on or before 18 December 2026.

3. Information Rights. The Company will deliver unaudited quarterly financial statements within 45 days after the end of each fiscal quarter.

4. Maturity. If no Equity Financing has occurred, the Investor may elect repayment of the purchase amount after the Maturity Date of 30 June 2027.

5. Miscellaneous. This letter is governed by the laws of the State of Delaware.

Acme Robotics, Inc.  -  By: J. Okafor, Chief Executive Officer"""
pdf.multi_cell(0, 6, body)
pdf.output("examples/inbox/01_acme_safe_side_letter.pdf")
