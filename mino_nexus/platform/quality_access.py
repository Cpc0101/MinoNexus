"""Quality assets are shared by project membership, never by document owner."""
from mino_nexus.platform.identity import require_user_id
from mino_nexus.models.project import Project, App
from mino_nexus.models.project_member import ProjectMember


def project_actor(db, project_id):
    actor = require_user_id()
    project = db.get(Project, project_id)
    if project is None or (project.created_by != actor and db.get(ProjectMember, (project_id, actor)) is None):
        raise ValueError('project_missing')
    return actor


def validate_apps(db, project_id, app_ids):
    ids = list(dict.fromkeys(app_ids or []))
    if len(ids) > 100 or any(not isinstance(value, str) or not value for value in ids):
        raise ValueError('app_scope_invalid')
    actual = {row.id for row in db.query(App).filter(App.project_id == project_id, App.id.in_(ids))}
    if set(ids) != actual:
        raise ValueError('app_scope_invalid')
    return ids
