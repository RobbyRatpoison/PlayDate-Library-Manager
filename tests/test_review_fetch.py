"""fetch_review_data after Steam retired store.steampowered.com/appreviews (2026-10-22): it must call the keyless
IUserReviewsService/GetAppReviews method with the parameters that keep the all-language totals, and a bad answer
must be a failed fetch (None), never "No Reviews" (which would overwrite stored data)."""
import json

import scrapers


class _Resp:
    def __init__(self, status=200, body=None, text=None):
        self.status_code = status
        self._body = body
        self.text = text if text is not None else json.dumps(body)
        self.headers = {}

    def json(self):
        if self._body is None:
            raise ValueError('not json')
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class _Session:
    def __init__(self, resp):
        self.resp, self.calls = resp, []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params))
        return self.resp


def _summary(total, positive, desc='Very Positive'):
    return {'response': {'success': 1, 'query_summary': {'total_reviews': total, 'total_positive': positive,
                                                         'total_negative': total - positive, 'review_score_desc': desc}}}


def test_calls_the_new_endpoint_with_the_parameters_that_keep_all_language_totals():
    s = _Session(_Resp(body=_summary(1000, 900)))
    got = scrapers.fetch_review_data(440, session=s)
    url, params = s.calls[0]
    assert url == 'https://api.steampowered.com/IUserReviewsService/GetAppReviews/v1/'
    assert json.loads(params['input_json']) == {'appid': 440, 'languages': ['all'], 'purchase_type': 1, 'num_per_page': 1}
    assert got['total_reviews'] == 1000 and got['positive_reviews'] == 900 and got['review_percentage'] == 90
    assert got['review_score'] == 'Very Positive' and isinstance(got['weighted_percentage'], int)


def test_score_text_rules_are_unchanged():
    assert scrapers.fetch_review_data(1, session=_Session(_Resp(body=_summary(0, 0))))['review_score'] == 'No Reviews'
    assert scrapers.fetch_review_data(1, session=_Session(_Resp(body=_summary(9, 9))))['review_score'] == 'Not Enough Reviews'


def test_a_bad_answer_is_a_failed_fetch_not_no_reviews():
    html = _Resp(text='<!DOCTYPE html><title>Welcome to Steam</title>')            # what the retired URL gives
    assert scrapers.fetch_review_data(1, session=_Session(html)) is None
    assert scrapers.fetch_review_data(1, session=_Session(_Resp(body={'response': {}}))) is None
    assert scrapers.fetch_review_data(1, session=_Session(_Resp(500, body={}))) is None


def test_a_429_still_raises_for_the_pool_backoff():
    r = _Resp(429, body={})
    try:
        scrapers.fetch_review_data(1, session=_Session(r))
    except scrapers.RateLimitedError:
        return
    raise AssertionError('expected RateLimitedError')
