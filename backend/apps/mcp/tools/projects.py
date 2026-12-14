"""Read-only project details from the web's existing visibility-filtered project reads."""
from apps.projects.services.projects import read_projects
from .. import errors, results
from ..registry import USER_DATA, ToolResult, obj, register
from ..runtime import db
from ..shapes import iso


def project_detail(user, identifier):
    row = next((row for row in read_projects(user) if row['id'] == identifier), None)
    if row is None:
        raise errors.ToolError(errors.NOT_FOUND, 'No such project is visible to you. Use list_folders for project ids.')
    return {'id': row['id'], 'name': row['name'], 'brief': row.get('brief'),
            'createdAt': iso(row['createdAt']), 'updatedAt': iso(row['updatedAt']),
            'folders': [{'id': folder['id'], 'name': folder['name']} for folder in row['folders']]}


@register(
    name='get_project', title='Read a project', scope='veevee.read', read_only=True,
    description=('Read a visible project name, brief and folders. Get project ids from list_folders. ' + USER_DATA),
    input_schema=obj({'id': results.UUID}, ('id',)),
    output_schema=results.obj({'project': results.obj({
        'id': results.STRING, 'name': results.STRING, 'brief': results.nullable(results.STRING),
        'createdAt': results.STRING, 'updatedAt': results.STRING,
        'folders': {'type': 'array', 'items': results.obj({'id': results.STRING, 'name': results.STRING})}})}))
async def get_project(call):
    project = await db(project_detail, call.principal.user, call.arguments['id'].lower())
    return ToolResult({'project': project}, f"Read project {project['name']}.")
