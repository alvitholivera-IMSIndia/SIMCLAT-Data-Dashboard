"""Builds demo_results.xlsx with MADE-UP students in the same layout as the real 'Batch' sheet.
Never put real student data in this repository."""
import random
import openpyxl

random.seed(7)
FIRST = ["Aarav", "Diya", "Kabir", "Ishita", "Vihaan", "Anaya", "Rohan", "Meera", "Arjun", "Sara", "Neel", "Tara", "Dev", "Riya", "Yash", "Kiara"]
LAST = ["Shah", "Iyer", "Khan", "Nair", "Gupta", "Rao", "Das", "Mehta", "Bose", "Singh", "Patil", "Joshi"]
CENTERS = [("Online", "Online", "CLAT comprehensive Online 2027"), ("Deccan", "Deccan", "CLAT Comprehensive Classroom Pro 2027"),
           ("Vashi", "Vashi - IMS LAW", "CLAT Comprehensive Classroom Pro 2027"), ("Delhi", "Delhi", "CLAT Comprehensive Classroom Pro 2027")]
TESTS = [("3367-a", "SimCLAT 1 (2027)"), ("3368-a", "SimCLAT 2 (2027)"), ("3369-a", "SimCLAT 3 (2027)")]
SEC = [("English Language", 24), ("Current Affairs and General Knowledge", 30), ("Legal Reasoning", 30),
       ("Logical Reasoning", 24), ("Quantitative Techniques", 12)]

students = []
for i in range(1, 121):
    c = random.choice(CENTERS)
    branch = c[1]
    if c[0] == "Online" and random.random() < 0.3:
        branch = random.choice(["Guwahati", "Pune", "Patna"])
    students.append((f"STU{9000000 + i:010d}", f"{random.choice(FIRST)} {random.choice(LAST)}", c, branch))

hdr = ["imspin", "AIR Rank", "testId", "Name", "Branch", "Variant", "Total Score", "Overall Marks"]
for n, t in SEC:
    short = n.split(" and ")[0] if False else n
    hdr += [f"{n} Total Score", f"{n} Marks Obatined"]
hdr += ["SimTest Name", "Service Center Name", "Center Rank"]

wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Batch"; ws.append(hdr)
for tid, tname in TESTS:
    rows = []
    for pin, name, c, branch in students:
        if random.random() < 0.12:
            continue
        marks = [round(random.uniform(0.15, 0.95) * mx * 4) / 4 for _, mx in SEC]
        rows.append([pin, name, c, branch, marks, sum(marks)])
    rows.sort(key=lambda r: -r[5])
    per = {}
    for air, (pin, name, c, branch, marks, tot) in enumerate(rows, 1):
        center_label = c[0] + (" " if c[0] == "Vashi" and air % 3 == 0 else "")
        per[c[0]] = per.get(c[0], 0) + 1
        line = [pin, air, tid, name, branch, c[2], 120, tot]
        for (n, mx), m in zip(SEC, marks):
            line += [mx, m]
        line += [tname, center_label, per[c[0]], None, None]
        ws.append(line)
wb.save("demo_results.xlsx")
print("rows:", ws.max_row - 1)
