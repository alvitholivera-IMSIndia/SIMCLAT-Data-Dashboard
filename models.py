from flask_sqlalchemy import SQLAlchemy

db = SQLAlchemy()

# key, full label, short label. Totals live in <key>_total columns.
SECTIONS = [
    ("eng", "English Language", "Eng"),
    ("ca", "Current Affairs and General Knowledge", "CA"),
    ("legal", "Legal Reasoning", "Legal"),
    ("logical", "Logical Reasoning", "Logical"),
    ("quant", "Quantitative Techniques", "Quant"),
]


class User(db.Model):
    """Centre heads and admins. Students have no account: they log in with their IMS PIN."""
    __tablename__ = "users"
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), unique=True, nullable=False, index=True)
    name = db.Column(db.String(120), default="")
    password_hash = db.Column(db.String(255), nullable=False)
    is_admin = db.Column(db.Boolean, default=False, nullable=False)
    # comma separated Service Center names this head may see. "*" = all centres
    centers = db.Column(db.Text, default="")
    active = db.Column(db.Boolean, default=True, nullable=False)

    @property
    def center_list(self):
        return [c.strip() for c in (self.centers or "").split(",") if c.strip()]

    @property
    def sees_all(self):
        return self.is_admin or "*" in self.center_list


class Result(db.Model):
    """One row per student per test (a row of the Batch sheet)."""
    __tablename__ = "results"
    __table_args__ = (db.UniqueConstraint("imspin", "test_id", name="uq_pin_test"),)
    id = db.Column(db.Integer, primary_key=True)
    imspin = db.Column(db.String(40), nullable=False, index=True)
    test_id = db.Column(db.String(40), nullable=False)
    test_name = db.Column(db.String(160), index=True, default="")
    name = db.Column(db.String(200), default="")
    branch = db.Column(db.String(160), default="")
    variant = db.Column(db.String(200), default="")
    center = db.Column(db.String(160), index=True, default="")
    email = db.Column(db.String(255), default="")       # student's registered email, used as the login password
    air_rank = db.Column(db.Integer)
    center_rank = db.Column(db.Integer)
    total_score = db.Column(db.Float)
    overall = db.Column(db.Float)
    overall_att = db.Column(db.Float)                  # overall questions attempted
    eng = db.Column(db.Float); eng_total = db.Column(db.Float); eng_att = db.Column(db.Float)
    ca = db.Column(db.Float); ca_total = db.Column(db.Float); ca_att = db.Column(db.Float)
    legal = db.Column(db.Float); legal_total = db.Column(db.Float); legal_att = db.Column(db.Float)
    logical = db.Column(db.Float); logical_total = db.Column(db.Float); logical_att = db.Column(db.Float)
    quant = db.Column(db.Float); quant_total = db.Column(db.Float); quant_att = db.Column(db.Float)


class Meta(db.Model):
    __tablename__ = "meta"
    key = db.Column(db.String(60), primary_key=True)
    value = db.Column(db.Text, default="")


class LoginAttempt(db.Model):
    """Failed logins, used to slow down guessing."""
    __tablename__ = "login_attempts"
    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(100), index=True)
    at = db.Column(db.DateTime, index=True)
