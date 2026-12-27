"""Admin dashboard: stats, charts, app versions (APK/IPA upload)."""

from flask import request, jsonify
import os
from models.db import db
import services.storage_service as storage
from routes.admin_common import _require_admin, admin_bp, format_bytes


def _count(cursor, sql, params=None, default=0):
    try:
        cursor.execute(sql, params or ())
        row = cursor.fetchone()
        if not row:
            return default
        return list(row.values())[0] or default
    except Exception as e:
        print(f"[COUNT FAIL] {e} | SQL: {sql}")
        return default

@admin_bp.route("/overview/stats", methods=["GET"])
def get_overview_stats():
    try:
        if not _require_admin():
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                stats = {}
                stats['actives'] = {
                    'total': _count(cursor, """SELECT COUNT(DISTINCT user_id) AS c FROM user_activities
                        WHERE MONTH(activity_date)=MONTH(CURDATE()) AND YEAR(activity_date)=YEAR(CURDATE())"""),
                    'today': _count(cursor, "SELECT COUNT(DISTINCT user_id) AS c FROM user_activities WHERE activity_date = CURDATE()")
                }
                stats['users'] = {
                    'total': _count(cursor, """SELECT COUNT(*) AS c FROM users
                        WHERE MONTH(created_at)=MONTH(CURDATE()) AND YEAR(created_at)=YEAR(CURDATE()) AND is_admin_deleted = 0"""),
                    'today': _count(cursor, "SELECT COUNT(*) AS c FROM users WHERE DATE(created_at) = CURDATE() AND is_admin_deleted = 0")
                }
                stats['stories'] = {
                    'total': _count(cursor, """SELECT COUNT(*) AS c FROM updates
                        WHERE MONTH(created_at)=MONTH(CURDATE()) AND YEAR(created_at)=YEAR(CURDATE()) AND is_admin_deleted = 0"""),
                    'today': _count(cursor, "SELECT COUNT(*) AS c FROM updates WHERE DATE(created_at) = CURDATE() AND is_admin_deleted = 0")
                }
                stats['advertisers'] = {
                    'total': _count(cursor, """SELECT COUNT(*) AS c FROM advertisers
                        WHERE MONTH(created_at)=MONTH(CURDATE()) AND YEAR(created_at)=YEAR(CURDATE())"""),
                    'today': _count(cursor, "SELECT COUNT(*) AS c FROM advertisers WHERE DATE(created_at) = CURDATE()")
                }
                stats['clicks'] = {
                    'total': _count(cursor, """SELECT COUNT(*) AS c FROM ad_clicks
                        WHERE MONTH(created_at)=MONTH(CURDATE()) AND YEAR(created_at)=YEAR(CURDATE())"""),
                    'today': _count(cursor, "SELECT COUNT(*) AS c FROM ad_clicks WHERE DATE(created_at) = CURDATE()")
                }
                cursor.execute("SELECT COALESCE(SUM(amount_cents),0) AS c FROM ad_clicks_deduct_amount WHERE month_year = DATE_FORMAT(CURDATE(), '%Y-%m')")
                r = cursor.fetchone(); rev_total = (r['c'] / 100) if r and r['c'] else 0
                cursor.execute("SELECT COALESCE(SUM(amount_cents),0) AS c FROM ad_clicks_deduct_amount WHERE DATE(clicked_at) = CURDATE()")
                r = cursor.fetchone(); rev_today = (r['c'] / 100) if r and r['c'] else 0
                stats['revenue'] = {'total': rev_total, 'today': rev_today}
                stats['ads'] = {
                    'total': _count(cursor, """SELECT COUNT(*) AS c FROM ads
                        WHERE MONTH(created_at)=MONTH(CURDATE()) AND YEAR(created_at)=YEAR(CURDATE())"""),
                    'today': _count(cursor, "SELECT COUNT(*) AS c FROM ads WHERE DATE(created_at) = CURDATE()")
                }
                stats['story_reports'] = {
                    'total': _count(cursor, "SELECT COUNT(*) AS c FROM update_report"),
                    'pending': _count(cursor, "SELECT COUNT(*) AS c FROM update_report WHERE status='pending'")
                }
                stats['user_reports'] = {
                    'total': _count(cursor, "SELECT COUNT(*) AS c FROM user_reports"),
                    'pending': _count(cursor, "SELECT COUNT(*) AS c FROM user_reports WHERE status='pending'")
                }
                stats['ad_reports'] = {
                    'total': _count(cursor, "SELECT COUNT(*) AS c FROM ad_reports"),
                    'pending': _count(cursor, "SELECT COUNT(*) AS c FROM ad_reports WHERE status='pending'")
                }
                stats['feedback'] = {
                    'total': _count(cursor, "SELECT COUNT(*) AS c FROM issue_feedback_report"),
                    'pending': _count(cursor, "SELECT COUNT(*) AS c FROM issue_feedback_report WHERE status='pending'")
                }
                stats['messages'] = {
                    'total': _count(cursor, "SELECT COUNT(*) AS c FROM messages"),
                    'today': _count(cursor, "SELECT COUNT(*) AS c FROM messages WHERE DATE(created_at) = CURDATE()")
                }
                cursor.execute("SELECT COALESCE(SUM(total_storage - available_storage), 0) AS used FROM user_cloud")
                cloud_used_total = cursor.fetchone()['used'] or 0
                cursor.execute("SELECT COALESCE(SUM(total_storage - available_storage), 0) AS used FROM user_cloud WHERE DATE(updated_at) = CURDATE()")
                cloud_used_today = cursor.fetchone()['used'] or 0
                stats['cloud'] = {
                    'total': cloud_used_total,
                    'total_display': format_bytes(cloud_used_total),
                    'today': cloud_used_today,
                    'today_display': format_bytes(cloud_used_today)
                }
                stats['cloud_pictures'] = {
                    'total': _count(cursor, "SELECT COUNT(*) AS c FROM cloud_pictures"),
                    'today': _count(cursor, "SELECT COUNT(*) AS c FROM cloud_pictures WHERE DATE(created_at) = CURDATE()")
                }
                stats['moments'] = {
                    'total': _count(cursor, "SELECT COUNT(*) AS c FROM moments"),
                    'today': _count(cursor, "SELECT COUNT(*) AS c FROM moments WHERE DATE(created_at) = CURDATE()")
                }
                stats['user_status'] = {
                    'total': _count(cursor, "SELECT COUNT(*) AS c FROM user_status"),
                    'today': _count(cursor, "SELECT COUNT(*) AS c FROM user_status WHERE is_online = 1")
                }
                stats['sounds'] = {
                    'total': _count(cursor, "SELECT COUNT(*) AS c FROM update_sounds"),
                    'today': _count(cursor, "SELECT COUNT(*) AS c FROM update_sounds WHERE DATE(created_at) = CURDATE()")
                }
                return jsonify({'success': True, 'stats': stats}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500

@admin_bp.route("/overview/chart-data", methods=["POST"])
def get_chart_data():
    try:
        if not _require_admin():
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        data = request.json
        card_type = data.get('type')
        prev_month = data.get('prevMonth')
        curr_month = data.get('currMonth')
        if not card_type:
            return jsonify({'success': False, 'message': 'Card type is required'}), 400

        FULL = ['January','February','March','April','May','June','July','August','September','October','November','December']
        SHORT = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec']

        def parse_month(s):
            for i, n in enumerate(FULL):
                if s.startswith(n): return i + 1
            for i, n in enumerate(SHORT):
                if s.startswith(n): return i + 1
            return None

        pp = prev_month.split(' '); cp = curr_month.split(' ')
        pm = parse_month(pp[0]); cm = parse_month(cp[0])
        if pm is None or cm is None:
            return jsonify({'success': False, 'message': 'Invalid month format'}), 400
        py = int(pp[1]); cy = int(cp[1])
        import calendar
        dpm = calendar.monthrange(py, pm)[1]
        dcm = calendar.monthrange(cy, cm)[1]

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                prev_data, curr_data = [], []
                total1 = total2 = total3 = 0
                total1_d = total2_d = total3_d = "0"

                if card_type == 'cloud':
                    def fetch_cloud(m, y):
                        cursor.execute("""
                            SELECT DAY(updated_at) AS day,
                                   COALESCE(SUM(total_storage - available_storage),0) AS value
                            FROM user_cloud
                            WHERE MONTH(updated_at)=%s AND YEAR(updated_at)=%s
                            GROUP BY DAY(updated_at) ORDER BY day ASC
                        """, (m, y))
                        return cursor.fetchall()
                    prev_data = fetch_cloud(pm, py)
                    curr_data = fetch_cloud(cm, cy)
                    cursor.execute("SELECT COALESCE(SUM(total_storage - available_storage),0) AS c FROM user_cloud")
                    total1 = cursor.fetchone()['c'] or 0
                    cursor.execute("SELECT COALESCE(SUM(total_storage - available_storage),0) AS c FROM user_cloud WHERE DATE(updated_at)=CURDATE()")
                    total2 = cursor.fetchone()['c'] or 0
                    total3 = total2
                    total1_d = format_bytes(total1)
                    total2_d = format_bytes(total2)
                    total3_d = format_bytes(total3)
                elif card_type == 'revenue':
                    def fetch_rev(m, y):
                        cursor.execute("""
                            SELECT DAY(clicked_at) AS day, COALESCE(SUM(amount_cents),0)/100 AS value
                            FROM ad_clicks_deduct_amount
                            WHERE MONTH(clicked_at)=%s AND YEAR(clicked_at)=%s
                            GROUP BY DAY(clicked_at) ORDER BY day ASC
                        """, (m, y))
                        return cursor.fetchall()
                    prev_data = fetch_rev(pm, py); curr_data = fetch_rev(cm, cy)
                    cursor.execute("SELECT COALESCE(SUM(amount_cents),0)/100 AS c FROM ad_clicks_deduct_amount")
                    total1 = cursor.fetchone()['c'] or 0
                    cursor.execute("SELECT COALESCE(SUM(amount_cents),0)/100 AS c FROM ad_clicks_deduct_amount WHERE DATE(clicked_at)=CURDATE()")
                    total2 = cursor.fetchone()['c'] or 0
                    cursor.execute("SELECT COALESCE(SUM(amount_cents),0)/100 AS c FROM ad_clicks_deduct_amount WHERE month_year=DATE_FORMAT(CURDATE(),'%Y-%m')")
                    total3 = cursor.fetchone()['c'] or 0
                    total1_d = f"${total1:,.2f}"; total2_d = f"${total2:,.2f}"; total3_d = f"${total3:,.2f}"
                else:
                    TABLE_MAP = {
                        'actives':       ('activity_date', 'user_activities', '', 'COUNT(DISTINCT user_id)'),
                        'users':         ('created_at',    'users',           'AND is_admin_deleted = 0', 'COUNT(*)'),
                        'stories':       ('created_at',    'updates',         'AND is_admin_deleted = 0', 'COUNT(*)'),
                        'advertisers':   ('created_at',    'advertisers',     '', 'COUNT(*)'),
                        'clicks':        ('created_at',    'ad_clicks',       '', 'COUNT(*)'),
                        'ads':           ('created_at',    'ads',             '', 'COUNT(*)'),
                        'story_reports': ('created_at',    'update_report',    '', 'COUNT(*)'),
                        'user_reports':  ('created_at',    'user_reports',    '', 'COUNT(*)'),
                        'ad_reports':    ('created_at',    'ad_reports',      '', 'COUNT(*)'),
                        'feedback':      ('created_at',    'issue_feedback_report', '', 'COUNT(*)'),
                        'messages':      ('created_at',    'messages',        '', 'COUNT(*)'),
                        'cloud_pictures':('created_at',    'cloud_pictures',  '', 'COUNT(*)'),
                        'moments':       ('created_at',    'moments',         '', 'COUNT(*)'),
                        'user_status':   ('updated_at',    'user_status',     '', 'COUNT(*)'),
                        'sounds':        ('created_at',    'update_sounds',    '', 'COUNT(*)'),
                    }
                    cfg = TABLE_MAP.get(card_type)
                    if not cfg:
                        return jsonify({'success': False, 'message': f'Unknown type: {card_type}'}), 400
                    date_col, table, extra, agg = cfg

                    def fetch_series(m, y):
                        cursor.execute(f"""
                            SELECT DAY({date_col}) AS day, {agg} AS value
                            FROM {table}
                            WHERE MONTH({date_col})=%s AND YEAR({date_col})=%s {extra}
                            GROUP BY DAY({date_col}) ORDER BY day ASC
                        """, (m, y))
                        return cursor.fetchall()

                    prev_data = fetch_series(pm, py)
                    curr_data = fetch_series(cm, cy)
                    cursor.execute(f"SELECT {agg} AS c FROM {table} WHERE 1=1 {extra}")
                    total1 = cursor.fetchone()['c'] or 0
                    cursor.execute(f"SELECT {agg} AS c FROM {table} WHERE DATE({date_col})=CURDATE() {extra}")
                    total2 = cursor.fetchone()['c'] or 0
                    if card_type == 'story_reports':
                        total3 = _count(cursor, "SELECT COUNT(*) AS c FROM update_report WHERE status='resolved'")
                    elif card_type == 'user_reports':
                        total3 = _count(cursor, "SELECT COUNT(*) AS c FROM user_reports WHERE status='resolved'")
                    elif card_type == 'ad_reports':
                        total3 = _count(cursor, "SELECT COUNT(*) AS c FROM ad_reports WHERE status='resolved'")
                    elif card_type == 'feedback':
                        total3 = _count(cursor, "SELECT COUNT(*) AS c FROM issue_feedback_report WHERE status='resolved'")
                    elif card_type == 'clicks':
                        total3 = _count(cursor, "SELECT COUNT(DISTINCT ip_address) AS c FROM ad_clicks")
                    elif card_type == 'ads':
                        total3 = _count(cursor, "SELECT COUNT(*) AS c FROM ads WHERE status=1")
                    elif card_type == 'users':
                        total3 = _count(cursor, "SELECT COUNT(*) AS c FROM updates WHERE is_admin_deleted=0")
                    elif card_type == 'stories':
                        total3 = _count(cursor, "SELECT COUNT(*) AS c FROM likes")
                    elif card_type == 'advertisers':
                        total3 = _count(cursor, "SELECT COUNT(*) AS c FROM ads")
                    elif card_type == 'messages':
                        total3 = _count(cursor, "SELECT COUNT(*) AS c FROM messages WHERE is_read=0")
                    elif card_type == 'cloud_pictures':
                        total3 = _count(cursor, "SELECT COALESCE(SUM(file_size),0) AS c FROM cloud_pictures")
                    elif card_type == 'moments':
                        total3 = _count(cursor, "SELECT COUNT(*) AS c FROM moments WHERE is_active=1")
                    elif card_type == 'user_status':
                        total3 = _count(cursor, "SELECT COUNT(*) AS c FROM user_status WHERE is_online=1")
                    elif card_type == 'sounds':
                        total3 = _count(cursor, "SELECT COUNT(*) AS c FROM sound_reports")
                    total1_d = str(total1); total2_d = str(total2); total3_d = str(total3)

                prev_fmt = []
                curr_fmt = []
                for d in range(1, dpm + 1):
                    v = next((x['value'] for x in prev_data if x['day'] == d), 0)
                    prev_fmt.append({'day': d, 'value': v})
                for d in range(1, dcm + 1):
                    v = next((x['value'] for x in curr_data if x['day'] == d), 0)
                    curr_fmt.append({'day': d, 'value': v})

                return jsonify({
                    'success': True, 'prevMonth': prev_month, 'currMonth': curr_month,
                    'prevData': prev_fmt, 'currData': curr_fmt,
                    'total1': total1_d, 'total2': total2_d, 'total3': total3_d
                }), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500

@admin_bp.route("/overview/versions", methods=["GET"])
def get_overview_versions():
    if not _require_admin():
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401
    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT id, name, version, file_type, file_size, whats_new, downloads, today_downloads, release_date
                FROM app_versions ORDER BY release_date DESC, id DESC
            """)
            versions = cursor.fetchall()
            return jsonify({'success': True, 'versions': [{
                'id': v['id'], 'name': v['name'], 'version': v['version'],
                'file_type': v['file_type'], 'file_size': v['file_size'],
                'whats_new': v['whats_new'], 'downloads': v['downloads'] or 0,
                'today_downloads': v['today_downloads'] or 0,
                'release_date': v['release_date'].strftime('%d %B %Y') if v['release_date'] else None
            } for v in versions]}), 200
    finally:
        db.return_connection(conn)

@admin_bp.route("/overview/versions/<int:version_id>", methods=["GET"])
def get_version_details(version_id):
    if not _require_admin():
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401
    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT id, name, version, file_type, file_size, whats_new, downloads, today_downloads, release_date
                FROM app_versions WHERE id = %s
            """, (version_id,))
            v = cursor.fetchone()
            if not v:
                return jsonify({'success': False, 'message': 'Version not found'}), 404
            return jsonify({'success': True, 'version': {
                'id': v['id'], 'name': v['name'], 'version': v['version'],
                'file_type': v['file_type'], 'file_size': v['file_size'],
                'whats_new': v['whats_new'], 'downloads': v['downloads'] or 0,
                'today_downloads': v['today_downloads'] or 0,
                'release_date': v['release_date'].strftime('%d %B %Y') if v['release_date'] else None
            }}), 200
    finally:
        db.return_connection(conn)

@admin_bp.route("/overview/versions/upload", methods=["POST"])
def upload_version():
    if not _require_admin():
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401
    try:
        name = request.form.get('name')
        version = request.form.get('version')
        whats_new = request.form.get('whats_new', '')
        platform = request.form.get('platform', 'apk')
        file = request.files.get('file')
        if not name or not version or not file:
            return jsonify({'success': False, 'message': 'Name, version and file are required'}), 400
        file.seek(0, os.SEEK_END)
        sz = file.tell(); file.seek(0)
        file_size = f"{sz/(1024*1024):.1f} MB" if sz >= 1024*1024 else f"{sz/1024:.1f} KB"
        ext = file.filename.rsplit('.', 1)[1].lower() if '.' in file.filename else platform
        filename = f"{name.replace(' ', '_')}_{version}.{ext}"
        file_url = storage.save(file, 'versions', filename)   # local folder or Cloudinary
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    INSERT INTO app_versions (name, version, file_url, file_type, file_size, whats_new, downloads, today_downloads, release_date)
                    VALUES (%s, %s, %s, %s, %s, %s, 0, 0, CURDATE())
                """, (name, version, file_url, platform.upper(), file_size, whats_new))
                conn.commit()
                return jsonify({'success': True, 'message': 'Version uploaded'}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500
