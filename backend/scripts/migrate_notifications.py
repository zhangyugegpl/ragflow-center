"""Preview by default; apply only during a controlled upgrade."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import engine_for
from app.notification_migration import migrate_notifications
from app.settings import get_settings


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='通知管理数据库升级（默认仅预览）')
    parser.add_argument('--apply', action='store_true', help='备份并停止API/worker后应用新增表和列')
    options = parser.parse_args()
    print(json.dumps(migrate_notifications(engine_for(get_settings().database_url), apply=options.apply), ensure_ascii=False))
