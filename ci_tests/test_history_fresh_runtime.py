"""History must work before the first collection and survive a service restart."""
from fastapi.testclient import TestClient


def test_fresh_runtime_history_and_restart_preserve_records(isolated_collect_env, monkeypatch):
    import web_server
    from services.history_db import HistoryDatabase

    key = 'isolated-history-startup-regression'
    monkeypatch.setenv('DOUYIN_GET_FORCE_AUTH', '1')
    monkeypatch.setenv('DOUYIN_GET_ACCESS_KEY', key)
    headers = {'Authorization': 'Bearer ' + key}
    db_path = isolated_collect_env / 'datas/sqlite/douyin.db'
    assert not db_path.exists()
    with TestClient(web_server.app) as client:
        response = client.get('/api/history/operations', headers=headers)
        assert response.status_code == 200
        assert response.json()['data']['total'] == 0
        db = HistoryDatabase()
        operation_id = db.create_operation('single', 'work', 'isolated-history-check')
        db.finish_operation(operation_id, 'success', total_fetched=1)
        db.close_thread_conn()
    with TestClient(web_server.app) as client:
        response = client.get('/api/history/operations/' + operation_id, headers=headers)
        assert response.status_code == 200
        operation = HistoryDatabase().get_operation(operation_id)
        assert operation['status'] == 'success'
        assert operation['target_value'] == 'isolated-history-check'
        assert operation['total_fetched'] == 1
