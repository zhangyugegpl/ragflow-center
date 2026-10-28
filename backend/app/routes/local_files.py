from fastapi import APIRouter, Depends, Query, Request

from app.core import public_value
from app.local_storage import folder_files, local_folders
from .common import database, file_json


router = APIRouter()


def page_rows(rows, page, page_size):
    total = len(rows)
    return {'items': rows[(page - 1) * page_size:page * page_size], 'page': page,
            'page_size': page_size, 'total': total, 'has_more': page * page_size < total}


@router.get('/local-folders')
def folders(request: Request, page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
            instance_id: str | None = None, db=Depends(database, scope='function')):
    rows = [{key: folder[key] for key in ['id', 'name', 'created_at']} | {'file_count': len(folder['files'])}
            for folder in local_folders(db, request.app.state.settings, instance_id)]
    return public_value(page_rows(rows, page, page_size))


@router.get('/local-folders/{id}/files')
def files(id: str, request: Request, page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
          instance_id: str | None = None, db=Depends(database, scope='function')):
    result = page_rows(folder_files(db, request.app.state.settings, id, instance_id), page, page_size)
    result['items'] = [file_json(db, item) for item in result['items']]
    return result
