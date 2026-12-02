import api
import pytest
from mongoengine.queryset import QuerySet
from pymongo.errors import OperationFailure

from blockchain import blockchain_analyzer


def test_empty_supply_routes_and_aggregation_failure(clean_database, monkeypatch):
    monkeypatch.setattr(blockchain_analyzer, 'get_hashrate', lambda: 123)
    with api.app.test_client() as client:
        response = client.get('/status')
        assert response.status_code == 200
        assert response.get_json()['total_coin_supply'] == 0
        response = client.get('/richestwallets?limit=1')
        assert response.status_code == 200
        assert response.get_json() == []

    clean_database.query_cache_v2.delete_many({})

    def fail(*args, **kwargs):
        raise OperationFailure('aggregation failed')

    monkeypatch.setattr(QuerySet, 'aggregate', fail)
    with pytest.raises(OperationFailure, match='aggregation failed'):
        blockchain_analyzer.BlockchainAnalyzer().total_coin_supply()


def test_status_http_contract_and_cache(chain_data, address_aggregations, monkeypatch):
    monkeypatch.setattr(blockchain_analyzer, 'get_hashrate', lambda: 123)
    with api.app.test_client() as client:
        for _ in range(2):
            response = client.get('/status')
            assert response.status_code == 200
            assert response.get_json() == {
                'height': 10, 'hashrate': 123, 'total_coin_supply': 7.0,
            }
    assert len(address_aggregations) == 1


def test_nonempty_count_http_contract_and_cache(chain_data, address_aggregations):
    with api.app.test_client() as client:
        for _ in range(2):
            response = client.get('/nonemptywalletsnumber')
            assert response.status_code == 200
            assert response.get_json() == 1
    assert len(address_aggregations) == 1
