import os
import csv
import io
import uuid
import re
from datetime import datetime, timedelta
from functools import wraps

from flask import (
    Flask, render_template, redirect, url_for, request,
    flash, abort, send_from_directory, jsonify, Response
)
from flask_sqlalchemy import SQLAlchemy
from flask_login import (
    LoginManager, UserMixin, login_user, login_required,
    logout_user, current_user
)
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from PIL import Image, UnidentifiedImageError
from config import Config
from sqlalchemy import inspect, text

app = Flask(__name__)
app.config.from_object(Config)

os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
os.makedirs(os.path.join(app.root_path, "instance"), exist_ok=True)

db = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view = "login"
login_manager.login_message = "Please log in to continue."
login_manager.login_message_category = "info"

ALLOWED_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}
CATEGORIES = {
    "waste": "Illegal waste dumping",
    "drainage": "Blocked drainage",
    "flooding": "Flooding",
    "other": "Other environmental issue",
}


class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    full_name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(150), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    is_admin = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    reports = db.relationship("Report", backref="reporter", lazy=True, foreign_keys="Report.user_id")

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)


class Report(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    reference = db.Column(db.String(20), unique=True, nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    category = db.Column(db.String(30), nullable=False)
    description = db.Column(db.Text, nullable=False)
    location = db.Column(db.String(200), nullable=False)
    image_filename = db.Column(db.String(255), nullable=False)
    status = db.Column(db.String(30), default="Submitted", nullable=False)
    ai_category = db.Column(db.String(100))
    ai_summary = db.Column(db.Text)
    ai_severity = db.Column(db.String(30))
    ai_recommended_priority = db.Column(db.String(20))
    ai_risk_reason = db.Column(db.Text)
    ai_recommendation = db.Column(db.Text)
    ai_confidence = db.Column(db.String(20))
    latitude = db.Column(db.Float)
    longitude = db.Column(db.Float)

    # Administrator-controlled complaint management
    priority = db.Column(db.String(20), default="Medium", nullable=False)
    assigned_department = db.Column(db.String(120))
    assigned_officer = db.Column(db.String(120))
    resolution_notes = db.Column(db.Text)
    resolution_image_filename = db.Column(db.String(255))
    resolved_at = db.Column(db.DateTime)
    verified_at = db.Column(db.DateTime)
    verified_by_id = db.Column(db.Integer, db.ForeignKey("user.id"))

    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class ReportUpdate(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    report_id = db.Column(
        db.Integer, db.ForeignKey("report.id"), nullable=False, index=True
    )
    actor_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    action = db.Column(db.String(100), nullable=False)
    notes = db.Column(db.Text)
    status = db.Column(db.String(40))
    image_filename = db.Column(db.String(255))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    report = db.relationship(
        "Report",
        backref=db.backref(
            "updates", lazy=True, cascade="all, delete-orphan"
        )
    )
    actor = db.relationship("User")


class CareConversation(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    messages = db.relationship(
        "CareMessage",
        backref="conversation",
        lazy=True,
        cascade="all, delete-orphan",
        order_by="CareMessage.created_at"
    )


class CareMessage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    conversation_id = db.Column(
        db.Integer, db.ForeignKey("care_conversation.id"),
        nullable=False, index=True
    )
    sender = db.Column(db.String(20), nullable=False)
    content = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class ComplaintFollowUp(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    report_id = db.Column(db.Integer, db.ForeignKey("report.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    message = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(30), default="New", nullable=False)
    admin_response = db.Column(db.Text)
    responded_by_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


def generate_unique_report_reference():
    """Generate a random complaint reference that is not already in use."""
    while True:
        reference = "CCA-" + uuid.uuid4().hex[:8].upper()
        if not Report.query.filter_by(reference=reference).first():
            return reference


@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not current_user.is_authenticated:
            return redirect(url_for("admin_login", next=request.url))
        if not current_user.is_admin:
            abort(403)
        return view(*args, **kwargs)
    return wrapped


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


@app.context_processor
def inject_globals():
    return {"CATEGORIES": CATEGORIES}


@app.route("/")
def home():
    if current_user.is_authenticated:
        return dashboard()
    return render_template("index.html")


@app.route("/register", methods=["GET", "POST"])
def register():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        name = request.form.get("full_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")

        if not name or len(name) < 2:
            flash("Please enter your full name.", "error")
        elif "@" not in email or len(email) > 150:
            flash("Please enter a valid email address.", "error")
        elif User.query.filter_by(email=email).first():
            flash("An account with that email already exists.", "error")
        elif len(password) < 8:
            flash("Your password must contain at least 8 characters.", "error")
        elif password != confirm:
            flash("Your passwords do not match.", "error")
        else:
            user = User(full_name=name, email=email)
            user.set_password(password)
            db.session.add(user)
            db.session.commit()
            login_user(user)
            flash("Welcome to CleanCalabar AI. Your account is ready.", "success")
            return redirect(url_for("dashboard"))

    return render_template("auth.html", mode="register")


@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = User.query.filter_by(email=email).first()

        if user and user.check_password(password):
            login_user(user)
            flash("Welcome back.", "success")
            return redirect(url_for("admin_dashboard" if user.is_admin else "dashboard"))

        flash("Incorrect email or password.", "error")

    return render_template("auth.html", mode="login")


@app.route("/logout")
@login_required
def logout():
    logout_user()
    flash("You have been logged out.", "success")
    return redirect(url_for("home"))


def get_filtered_admin_reports():
    query = Report.query

    category = request.args.get("category", "").strip()
    severity = request.args.get("severity", "").strip().lower()
    start_date = request.args.get("start_date", "").strip()
    end_date = request.args.get("end_date", "").strip()

    if category in CATEGORIES:
        query = query.filter_by(category=category)

    if severity in {"low", "medium", "high", "critical"}:
        query = query.filter(
            db.func.lower(Report.ai_severity) == severity
        )

    if start_date:
        try:
            start = datetime.strptime(start_date, "%Y-%m-%d")
            query = query.filter(Report.created_at >= start)
        except ValueError:
            pass

    if end_date:
        try:
            end = datetime.strptime(end_date, "%Y-%m-%d") + timedelta(days=1)
            query = query.filter(Report.created_at < end)
        except ValueError:
            pass

    return query.order_by(Report.created_at.desc()).all()


@app.route("/admin/reports/export")
@admin_required
def export_admin_reports():
    reports = get_filtered_admin_reports()

    output = io.StringIO()
    writer = csv.writer(output)

    writer.writerow([
        "Reference", "Reporter", "Category", "AI Severity",
        "Status", "Location", "Description", "Date Submitted"
    ])

    for report in reports:
        writer.writerow([
            report.reference,
            report.reporter.full_name if report.reporter else "",
            CATEGORIES.get(report.category, report.category),
            report.ai_severity or "Unassessed",
            report.status,
            report.location,
            report.description,
            report.created_at.strftime("%Y-%m-%d %H:%M") if report.created_at else ""
        ])

    response = Response(
        output.getvalue(),
        mimetype="text/csv"
    )
    response.headers["Content-Disposition"] = (
        "attachment; filename=cleancalabar-environmental-reports.csv"
    )
    return response


@app.route("/dashboard")
@login_required
def dashboard():
    reports = Report.query.filter_by(user_id=current_user.id).order_by(
        Report.created_at.desc()
    ).all()

    admin_reports = []
    admin_stats = {}

    if current_user.is_admin:
        admin_reports = get_filtered_admin_reports()

        admin_stats = {
            "total": Report.query.count(),
            "pending": Report.query.filter_by(status="Submitted").count(),
            "reviewing": Report.query.filter_by(status="Under review").count(),
            "resolved": Report.query.filter_by(status="Resolved").count(),
            "users": User.query.count()
        }

    # Administrators see platform-wide analytics.
    # Community members see analytics from their own reports.
    analytics_reports = admin_reports if current_user.is_admin else reports

    # Last six calendar months, including months with zero reports.
    today = datetime.now()
    month_labels = []
    month_values = []

    for offset in reversed(range(6)):
        total_months = today.year * 12 + today.month - 1 - offset
        year = total_months // 12
        month = total_months % 12 + 1
        month_labels.append(datetime(year, month, 1).strftime("%b %Y"))

        count = sum(
            1 for report in analytics_reports
            if report.created_at
            and report.created_at.year == year
            and report.created_at.month == month
        )
        month_values.append(count)

    category_counts = {}
    for report in analytics_reports:
        category_name = CATEGORIES.get(report.category, report.category or "Other")
        category_counts[category_name] = category_counts.get(category_name, 0) + 1

    status_labels = ["Submitted", "Under review", "In progress", "Resolved"]
    status_values = [
        sum(1 for report in analytics_reports if report.status == status)
        for status in status_labels
    ]

    chart_data = {
        "months": month_labels,
        "monthly": month_values,
        "categories": list(category_counts.keys()),
        "category_values": list(category_counts.values()),
        "statuses": status_labels,
        "status_values": status_values
    }

    return render_template(
        "dashboard.html",
        reports=reports,
        admin_reports=admin_reports,
        admin_stats=admin_stats,
        chart_data=chart_data
    )


@app.route("/report/new", methods=["GET", "POST"])
@login_required
def new_report():
    if request.method == "POST":
        category = request.form.get("category", "")
        description = request.form.get("description", "").strip()
        location = request.form.get("location", "").strip()
        photo = request.files.get("photo")

        latitude_raw = request.form.get("latitude", "").strip()
        longitude_raw = request.form.get("longitude", "").strip()
        latitude = None
        longitude = None
        coordinates_valid = True

        if latitude_raw or longitude_raw:
            try:
                latitude = float(latitude_raw)
                longitude = float(longitude_raw)
                coordinates_valid = (
                    -90 <= latitude <= 90 and
                    -180 <= longitude <= 180
                )
            except (TypeError, ValueError):
                coordinates_valid = False

            if not coordinates_valid:
                latitude = None
                longitude = None

        if category not in CATEGORIES:
            flash("Please select a valid problem category.", "error")
        elif len(description) < 10:
            flash("Please provide a description of at least 10 characters.", "error")
        elif not location or len(location) > 200:
            flash("Please enter the problem's location in Calabar.", "error")
        elif not coordinates_valid:
            flash("The GPS coordinates are invalid. Please try again.", "error")
        elif not photo or not photo.filename:
            flash("Please attach a photograph of the problem.", "error")
        elif not allowed_file(photo.filename):
            flash("Upload a JPG, JPEG, PNG or WEBP image.", "error")
        else:
            try:
                photo.stream.seek(0)
                image = Image.open(photo.stream)
                image.verify()
                photo.stream.seek(0)

                image = Image.open(photo.stream)
                image.thumbnail((1800, 1800))
                extension = image.format.lower()

                if extension not in {"jpeg", "png", "webp"}:
                    raise ValueError("Unsupported image format.")

                filename = f"{uuid.uuid4().hex}.{extension}"
                image_path = os.path.join(
                    app.config["UPLOAD_FOLDER"], filename
                )
                image.save(image_path, quality=85)

                # AI analysis is optional: reports are still saved
                # if Gemini is unavailable.
                ai_category = None
                ai_summary = None
                ai_severity = None
                ai_recommended_priority = None
                ai_risk_reason = None
                ai_recommendation = None
                ai_confidence = None

                try:
                    from services.ai_service import analyze_environmental_image

                    ai_result = analyze_environmental_image(
                        image_path,
                        category=category,
                        description=description,
                        location=location
                    )

                    if ai_result.get("success"):
                        findings = ai_result["analysis"]
                        ai_category = findings.get("category")
                        ai_severity = findings.get("severity")
                        ai_summary = findings.get("summary", "")
                        ai_recommended_priority = findings.get("recommended_priority")
                        ai_risk_reason = findings.get("risk_reason", "")
                        ai_recommendation = findings.get("recommendation", "")
                        ai_confidence = findings.get("confidence")

                except Exception as ai_error:
                    app.logger.warning(
                        "AI analysis could not run: %s", ai_error
                    )

                report = Report(
                    reference=generate_unique_report_reference(),
                    user_id=current_user.id,
                    category=category,
                    description=description,
                    location=location,
                    image_filename=filename,
                    latitude=latitude,
                    longitude=longitude,
                    ai_category=ai_category,
                    ai_summary=ai_summary,
                    ai_severity=ai_severity,
                    ai_recommended_priority=ai_recommended_priority,
                    ai_risk_reason=ai_risk_reason,
                    ai_recommendation=ai_recommendation,
                    ai_confidence=ai_confidence
                )

                db.session.add(report)
                db.session.commit()

                if ai_summary:
                    flash(
                        "Report submitted and AI image analysis completed.",
                        "success"
                    )
                else:
                    flash(
                        "Report submitted. AI analysis is temporarily unavailable.",
                        "success"
                    )

                return redirect(
                    url_for("dashboard") + "#reports"
                )

            except (UnidentifiedImageError, OSError, ValueError):
                flash(
                    "We could not read that image. Please choose another photo.",
                    "error"
                )

    return render_template("new_report.html")


@app.route("/reports/<int:report_id>")
@login_required
def report_detail(report_id):
    report = db.get_or_404(Report, report_id)
    if report.user_id != current_user.id and not current_user.is_admin:
        abort(403)
    return render_template("report_detail.html", report=report)


@app.route("/uploads/<filename>")
@login_required
def uploaded_file(filename):
    return send_from_directory(app.config["UPLOAD_FOLDER"], filename)


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if current_user.is_authenticated:
        if current_user.is_admin:
            return redirect(url_for("admin_dashboard"))
        logout_user()

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = User.query.filter_by(email=email, is_admin=True).first()

        if user and user.check_password(password):
            login_user(user)
            flash("Administrator access granted.", "success")
            return redirect(url_for("admin_dashboard"))

        flash("Invalid administrator email or password.", "error")

    return render_template("admin_login.html")


@app.route("/admin/logout")
@admin_required
def admin_logout():
    logout_user()
    flash("Administrator session ended.", "success")
    return redirect(url_for("admin_login"))


@app.route("/admin")
@admin_required
def admin_dashboard():
    reports = Report.query.order_by(Report.created_at.desc()).all()
    total = Report.query.count()
    pending = Report.query.filter_by(status="Submitted").count()
    reviewing = Report.query.filter_by(status="Under review").count()
    resolved = Report.query.filter_by(status="Resolved").count()
    users = User.query.count()
    return render_template(
        "admin.html", reports=reports, total=total,
        pending=pending, reviewing=reviewing, resolved=resolved, users=users
    )



def save_admin_evidence(upload):
    """Validate and save an administrator's resolution photograph."""
    if not upload or not upload.filename:
        return None

    if not allowed_file(upload.filename):
        raise ValueError("Use a JPG, JPEG, PNG or WEBP photograph.")

    upload.stream.seek(0)
    image = Image.open(upload.stream)
    image.verify()

    upload.stream.seek(0)
    image = Image.open(upload.stream)
    image.thumbnail((1800, 1800))

    image_format = image.format
    if image_format not in {"JPEG", "PNG", "WEBP"}:
        raise ValueError("Unsupported image format.")

    extension = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp"}[image_format]
    filename = f"{uuid.uuid4().hex}.{extension}"
    destination = os.path.join(app.config["UPLOAD_FOLDER"], filename)
    image.save(destination, quality=85)
    return filename


def record_report_update(report, action, notes=None, status=None,
                         image_filename=None):
    update = ReportUpdate(
        report_id=report.id,
        actor_id=current_user.id,
        action=action,
        notes=notes,
        status=status,
        image_filename=image_filename
    )
    db.session.add(update)


@app.route("/admin/reports/<int:report_id>/assign", methods=["POST"])
@admin_required
def assign_report(report_id):
    report = db.get_or_404(Report, report_id)

    priority = request.form.get("priority", "Medium").strip()
    department = request.form.get("department", "").strip()
    officer = request.form.get("officer", "").strip()
    notes = request.form.get("notes", "").strip()

    if priority not in {"Low", "Medium", "High", "Critical"}:
        abort(400)

    if len(department) > 120 or len(officer) > 120 or len(notes) > 2000:
        flash("One or more assignment fields are too long.", "error")
        return redirect(url_for("admin_dashboard"))

    report.priority = priority
    report.assigned_department = department or None
    report.assigned_officer = officer or None

    record_report_update(
        report,
        "Complaint assigned",
        notes or "Assignment details updated.",
        report.status
    )

    db.session.commit()
    flash(f"Assignment updated for {report.reference}.", "success")
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/reports/<int:report_id>/progress", methods=["POST"])
@admin_required
def update_report_progress(report_id):
    report = db.get_or_404(Report, report_id)

    notes = request.form.get("notes", "").strip()
    status = request.form.get("status", report.status).strip()
    allowed = {
        "Submitted", "Under review", "In progress",
        "Awaiting verification", "Resolved"
    }

    if status not in allowed:
        abort(400)

    if not notes and not (request.files.get("evidence") and request.files["evidence"].filename):
        flash("Add progress notes or a photograph before submitting.", "error")
        return redirect(url_for("admin_dashboard"))

    evidence = request.files.get("evidence")
    try:
        filename = save_admin_evidence(evidence)
    except (UnidentifiedImageError, OSError, ValueError):
        flash("The evidence photograph is invalid. Please upload a valid image.", "error")
        return redirect(url_for("admin_dashboard"))

    report.status = status

    if status == "Awaiting verification":
        report.resolved_at = datetime.utcnow()

    record_report_update(
        report,
        "Work progress updated",
        notes or "Progress photograph uploaded.",
        status,
        filename
    )

    db.session.commit()
    flash(f"Progress recorded for {report.reference}.", "success")
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/reports/<int:report_id>/verify", methods=["POST"])
@admin_required
def verify_report_resolution(report_id):
    report = db.get_or_404(Report, report_id)
    decision = request.form.get("decision", "").strip()
    notes = request.form.get("notes", "").strip()

    if decision not in {"approve", "reject"}:
        abort(400)

    if decision == "approve":
        report.status = "Resolved"
        report.resolved_at = report.resolved_at or datetime.utcnow()
        report.verified_at = datetime.utcnow()
        report.verified_by_id = current_user.id
        action = "Resolution verified"
    else:
        report.status = "In progress"
        report.verified_at = None
        report.verified_by_id = None
        action = "Resolution rejected - further work required"

    record_report_update(
        report,
        action,
        notes or ("Resolution approved." if decision == "approve"
                  else "Further work is required."),
        report.status
    )

    db.session.commit()
    flash(f"{report.reference}: {report.status}.", "success")
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/reports/<int:report_id>/status", methods=["POST"])
@admin_required
def update_report_status(report_id):
    report = db.get_or_404(Report, report_id)
    status = request.form.get("status")
    allowed_statuses = {"Submitted", "Under review", "In progress", "Resolved"}

    if status not in allowed_statuses:
        abort(400)

    report.status = status
    db.session.commit()
    flash(f"Report {report.reference} updated to {status}.", "success")
    return redirect(url_for("dashboard") + "#administration")




@app.route("/map")
@login_required
def environmental_map():
    return render_template("map.html")


@app.route("/api/reports")
@login_required
def reports_api():
    reports = Report.query.filter(
        Report.latitude.isnot(None),
        Report.longitude.isnot(None)
    ).order_by(Report.created_at.desc()).all()

    return jsonify([
        {
            "id": report.id,
            "reference": report.reference,
            "category": CATEGORIES.get(report.category, report.category),
            "description": report.description,
            "location": report.location,
            "latitude": report.latitude,
            "longitude": report.longitude,
            "status": report.status,
            "severity": report.ai_severity or "Unassessed",
            "created_at": report.created_at.strftime("%d %b %Y"),
            "url": url_for("report_detail", report_id=report.id)
        }
        for report in reports
    ])




@app.route("/care")
@login_required
def care():
    conversation = CareConversation.query.filter_by(
        user_id=current_user.id
    ).order_by(CareConversation.updated_at.desc()).first()

    if not conversation:
        conversation = CareConversation(user_id=current_user.id)
        db.session.add(conversation)
        db.session.commit()

        db.session.add(CareMessage(
            conversation_id=conversation.id,
            sender="assistant",
            content=(
                "Welcome to CleanCalabar AI CARE — your Citizen Assistance, "
                "Response & Escalation assistant. I can help you track a "
                "complaint, check recorded progress, or request a follow-up. "
                "How can I help you today?"
            )
        ))
        db.session.commit()

    followups = ComplaintFollowUp.query.filter_by(
        user_id=current_user.id
    ).order_by(ComplaintFollowUp.created_at.desc()).all()

    followup_items = [
        (item, db.session.get(Report, item.report_id))
        for item in followups
    ]

    return render_template(
        "care.html",
        conversation=conversation,
        followup_items=followup_items
    )


@app.route("/care/message", methods=["POST"])
@login_required
def care_message():
    from services.ai_service import generate_care_reply, is_environmental_message

    content = request.form.get("message", "").strip()
    conversation_id = request.form.get("conversation_id", type=int)

    if not content or len(content) > 2000:
        flash("Please enter a message of up to 2,000 characters.", "error")
        return redirect(url_for("care"))

    conversation = CareConversation.query.filter_by(
        id=conversation_id,
        user_id=current_user.id
    ).first() if conversation_id else None

    if not conversation:
        conversation = CareConversation(user_id=current_user.id)
        db.session.add(conversation)
        db.session.flush()

    db.session.add(CareMessage(
        conversation_id=conversation.id,
        sender="user",
        content=content
    ))

    reply = None
    complaint_context = None

    # Recognise complaint references independently of the AI model.
    reference_match = re.search(
        r"\bCCA[\s-]?([A-Z0-9]{4,16})\b",
        content,
        re.IGNORECASE
    )

    # Also recognise a numeric reference when the resident describes it
    # as a complaint/report reference or asks to track/check its status.
    if not reference_match and re.search(
        r"\b(reference|complaint|report|tracking|track|status)\b",
        content,
        re.IGNORECASE
    ):
        reference_match = re.search(r"\b([0-9]{6,12})\b", content)

    if reference_match:
        if reference_match.lastindex:
            reference = "CCA-" + reference_match.group(1).upper()
        else:
            reference = reference_match.group(0).upper()

        report = Report.query.filter(
            db.func.upper(Report.reference) == reference
        ).first()

        if not report:
            reply = (
                f"I checked the complaint records, but I could not find "
                f"a complaint with reference {reference}. This reference "
                "does not currently match a complaint in our database. "
                "Please check the number on your complaint receipt and "
                "send it again."
            )

        elif report.user_id != current_user.id and not current_user.is_admin:
            reply = (
                "I found that this reference cannot be accessed from your "
                "account. For privacy, I can only provide complaint details "
                "to the resident who submitted the report. Please sign in "
                "to the account used to submit it."
            )

        else:
            latest_update = ReportUpdate.query.filter_by(
                report_id=report.id
            ).order_by(ReportUpdate.created_at.desc()).first()

            latest_followup = ComplaintFollowUp.query.filter_by(
                report_id=report.id,
                user_id=report.user_id
            ).order_by(ComplaintFollowUp.created_at.desc()).first()

            category = CATEGORIES.get(report.category, report.category)
            department = report.assigned_department or "Not yet assigned"
            officer = report.assigned_officer or "Not yet assigned"

            reply = (
                f"I found your complaint, {report.reference}.\n\n"
                f"Issue: {category}\n"
                f"Location: {report.location}\n"
                f"Current status: {report.status}\n"
                f"Priority: {report.priority}\n"
                f"Assigned department: {department}\n"
                f"Assigned officer: {officer}\n"
            )

            if report.status == "Resolved":
                if report.verified_at:
                    reply += (
                        "\nGood news: the complaint is marked as resolved "
                        "and its resolution has been verified by an "
                        "administrator."
                    )
                else:
                    reply += (
                        "\nThe complaint is marked as resolved in the "
                        "records, but I cannot confirm that its resolution "
                        "has been independently verified."
                    )

                if report.resolution_notes:
                    reply += f"\nRecorded resolution: {report.resolution_notes}"

                if report.resolved_at:
                    reply += (
                        "\nResolution recorded on: "
                        f"{report.resolved_at.strftime('%d %b %Y')}."
                    )

            elif report.status == "Awaiting verification":
                reply += (
                    "\nWork has been reported on this complaint. It is "
                    "currently awaiting verification, so I cannot yet "
                    "confirm that the issue is fully resolved."
                )
                if report.resolution_notes:
                    reply += f"\nRecorded work details: {report.resolution_notes}"

            else:
                reply += (
                    "\nThis complaint is not marked as resolved. "
                    "Here is the latest recorded progress."
                )

            if latest_update:
                reply += (
                    f"\n\nLatest activity: {latest_update.action}."
                    f"\nDetails: {latest_update.notes or 'No additional details recorded.'}"
                    f"\nDate: {latest_update.created_at.strftime('%d %b %Y at %H:%M')}."
                )
            else:
                reply += "\n\nNo additional activity has been recorded yet."

            if latest_followup:
                reply += (
                    f"\n\nYour latest follow-up request is marked "
                    f"'{latest_followup.status}'."
                )
                if latest_followup.admin_response:
                    reply += (
                        f"\nAdministrator response: "
                        f"{latest_followup.admin_response}"
                    )

            followup_intent = re.search(
                r"\b(follow[\s-]?up|no response|no one has responded|"
                r"escalate|still waiting|chase|remind)\b",
                content,
                re.IGNORECASE
            )

            if followup_intent and is_environmental_message(content):
                followup = ComplaintFollowUp(
                    report_id=report.id,
                    user_id=current_user.id,
                    message=content,
                    status="New"
                )
                db.session.add(followup)

                record_report_update(
                    report,
                    "Resident requested CARE follow-up",
                    content,
                    report.status
                )

                reply += (
                    "\n\nI have recorded your follow-up request in the "
                    "administrator CARE inbox. It is awaiting human review. "
                    "This does not mean an officer has already acted."
                )

    if reply is None:
        reply = generate_care_reply(
            user_message=content,
            complaint_context=complaint_context
        )

    db.session.add(CareMessage(
        conversation_id=conversation.id,
        sender="assistant",
        content=reply
    ))

    conversation.updated_at = datetime.utcnow()
    db.session.commit()

    return redirect(url_for("care"))

@app.route("/admin/care")
@admin_required
def admin_care():
    followups = ComplaintFollowUp.query.order_by(
        ComplaintFollowUp.created_at.desc()
    ).all()

    followup_items = [
        (item, db.session.get(Report, item.report_id),
         db.session.get(User, item.user_id))
        for item in followups
    ]

    return render_template(
        "admin_care.html",
        followup_items=followup_items
    )


@app.route("/admin/care/follow-ups/<int:followup_id>/respond", methods=["POST"])
@admin_required
def respond_to_care_followup(followup_id):
    followup = db.get_or_404(ComplaintFollowUp, followup_id)
    response_text = request.form.get("response", "").strip()

    if not response_text or len(response_text) > 3000:
        flash("Enter an administrator response of up to 3,000 characters.", "error")
        return redirect(url_for("admin_care"))

    report = db.get_or_404(Report, followup.report_id)

    followup.admin_response = response_text
    followup.status = "Responded"
    followup.responded_by_id = current_user.id
    followup.updated_at = datetime.utcnow()

    record_report_update(
        report,
        "Administrator responded to CARE follow-up",
        response_text,
        report.status
    )

    # Deliver the administrator's response into the resident's CARE chat.
    conversation = CareConversation.query.filter_by(
        user_id=followup.user_id
    ).order_by(CareConversation.updated_at.desc()).first()

    if not conversation:
        conversation = CareConversation(user_id=followup.user_id)
        db.session.add(conversation)
        db.session.flush()

    notification_message = (
        f"An administrator has responded to your follow-up for "
        f"complaint {report.reference}.\n\n"
        f"Administrator response:\n{response_text}\n\n"
        f"Follow-up status: Responded. "
        f"This response does not automatically change your complaint's "
        f"overall status, which remains: {report.status}."
    )

    db.session.add(CareMessage(
        conversation_id=conversation.id,
        sender="assistant",
        content=notification_message
    ))

    conversation.updated_at = datetime.utcnow()

    db.session.commit()
    flash("Your response has been recorded and is visible to the resident.", "success")
    return redirect(url_for("admin_care"))


@app.route("/health")
def health():
    return {"status": "healthy", "application": "CleanCalabar AI"}


@app.cli.command("create-admin")
def create_admin():
    """Create an administrator account interactively."""
    import getpass

    email = input("Administrator email: ").strip().lower()
    name = input("Administrator name: ").strip()
    password = getpass.getpass("Password (minimum 12 characters): ")

    if not email or "@" not in email or not name or len(password) < 12:
        print("Invalid details. Use a valid email and a password of at least 12 characters.")
        return

    existing = User.query.filter_by(email=email).first()
    if existing:
        existing.is_admin = True
        existing.set_password(password)
        db.session.commit()
        print("Existing account promoted to administrator.")
        return

    user = User(full_name=name, email=email, is_admin=True)
    user.set_password(password)
    db.session.add(user)
    db.session.commit()
    print("Administrator account created successfully.")


with app.app_context():
    db.create_all()

    existing_columns = {
        column["name"]
        for column in inspect(db.engine).get_columns("report")
    }

    if "latitude" not in existing_columns:
        db.session.execute(
            text("ALTER TABLE report ADD COLUMN latitude FLOAT")
        )

    if "longitude" not in existing_columns:
        db.session.execute(
            text("ALTER TABLE report ADD COLUMN longitude FLOAT")
        )

    new_report_columns = {
        "priority": "VARCHAR(20) NOT NULL DEFAULT 'Medium'",
        "assigned_department": "VARCHAR(120)",
        "assigned_officer": "VARCHAR(120)",
        "resolution_notes": "TEXT",
        "resolution_image_filename": "VARCHAR(255)",
        "resolved_at": "DATETIME",
        "verified_at": "DATETIME",
        "verified_by_id": "INTEGER REFERENCES user(id)",
        "ai_recommended_priority": "VARCHAR(20)",
        "ai_risk_reason": "TEXT",
        "ai_recommendation": "TEXT",
        "ai_confidence": "VARCHAR(20)",
    }

    for column_name, column_type in new_report_columns.items():
        if column_name not in existing_columns:
            db.session.execute(
                text(
                    f"ALTER TABLE report ADD COLUMN "
                    f"{column_name} {column_type}"
                )
            )

    db.session.commit()


if __name__ == "__main__":
    app.run(debug=True)
