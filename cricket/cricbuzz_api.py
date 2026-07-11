"""
Cricbuzz API Wrapper (RapidAPI) - Enhanced with logging
"""
import requests
import logging
import time

logger = logging.getLogger(__name__)

BASE_URL = "https://unofficial-cricbuzz.p.rapidapi.com"
API_HOST = "unofficial-cricbuzz.p.rapidapi.com"


class CricbuzzAPI:
    
    @staticmethod
    def _headers(api_key):
        return {
            "Content-Type": "application/json",
            "x-rapidapi-host": API_HOST,
            "x-rapidapi-key": api_key
        }
    
    @staticmethod
    def _safe_get(url, api_key, max_retries=2, timeout=15):
        last_error = None
        for attempt in range(max_retries):
            try:
                logger.info(f"🏏 API Call: {url}")
                r = requests.get(url, headers=CricbuzzAPI._headers(api_key), timeout=timeout)
                logger.info(f"🏏 Response: {r.status_code} | Length: {len(r.text)}")
                
                if r.status_code == 200:
                    try:
                        data = r.json()
                        return data
                    except Exception as je:
                        logger.error(f"🏏 JSON parse error: {je} | Response: {r.text[:500]}")
                        return None
                elif r.status_code == 429:
                    logger.warning("🏏 Rate limit hit")
                    time.sleep(3)
                    continue
                elif r.status_code == 401 or r.status_code == 403:
                    logger.error(f"🏏 AUTH ERROR {r.status_code}: Check API key! Response: {r.text[:500]}")
                    return None
                else:
                    logger.error(f"🏏 API Error {r.status_code}: {r.text[:500]}")
                    last_error = f"HTTP {r.status_code}"
            except requests.exceptions.Timeout:
                logger.error(f"🏏 Timeout: {url}")
                last_error = "timeout"
            except Exception as e:
                logger.error(f"🏏 Exception: {e}")
                last_error = str(e)
            if attempt < max_retries - 1:
                time.sleep(2)
        return None
    
    @staticmethod
    def get_live_matches(api_key):
        if not api_key:
            logger.error("🏏 No API key")
            return []
        data = CricbuzzAPI._safe_get(f"{BASE_URL}/matches/v1/live", api_key)
        if data:
            parsed = CricbuzzAPI._parse_matches(data)
            logger.info(f"🏏 Live matches parsed: {len(parsed)}")
            return parsed
        return []
    
    @staticmethod
    def get_upcoming_matches(api_key):
        if not api_key:
            return []
        data = CricbuzzAPI._safe_get(f"{BASE_URL}/matches/v1/upcoming", api_key)
        if data:
            parsed = CricbuzzAPI._parse_matches(data)
            logger.info(f"🏏 Upcoming matches parsed: {len(parsed)}")
            return parsed
        return []
    
    @staticmethod
    def get_recent_matches(api_key):
        if not api_key:
            return []
        data = CricbuzzAPI._safe_get(f"{BASE_URL}/matches/v1/recent", api_key)
        if data:
            parsed = CricbuzzAPI._parse_matches(data)
            logger.info(f"🏏 Recent matches parsed: {len(parsed)}")
            return parsed
        return []
    
    @staticmethod
    def get_match_info(api_key, match_id):
        if not api_key or not match_id:
            return None
        return CricbuzzAPI._safe_get(f"{BASE_URL}/mcenter/v1/{match_id}", api_key)
    
    @staticmethod
    def _parse_matches(data):
        matches = []
        if not data or not isinstance(data, dict):
            logger.warning("🏏 Empty or invalid data")
            return matches
        
        try:
            type_matches = data.get('typeMatches', []) or []
            logger.info(f"🏏 typeMatches count: {len(type_matches)}")
            
            for type_match in type_matches:
                match_type_name = type_match.get('matchType', 'Unknown')
                series_matches = type_match.get('seriesMatches', []) or []
                logger.info(f"🏏 {match_type_name}: {len(series_matches)} series")
                
                for series in series_matches:
                    series_data = series.get('seriesAdWrapper', {})
                    if not series_data:
                        # Try alternative structure
                        series_data = series.get('adDetail', {})
                        if not series_data:
                            continue
                    
                    series_name = series_data.get('seriesName', '') or ''
                    matches_list = series_data.get('matches', []) or []
                    logger.info(f"🏏 Series '{series_name}': {len(matches_list)} matches")
                    
                    for m in matches_list:
                        try:
                            parsed = CricbuzzAPI._parse_single_match(m, series_name)
                            if parsed and parsed.get('match_id'):
                                matches.append(parsed)
                        except Exception as e:
                            logger.error(f"🏏 Single match parse error: {e}")
                            continue
        except Exception as e:
            logger.error(f"🏏 _parse_matches error: {e}", exc_info=True)
        
        logger.info(f"🏏 Total matches parsed: {len(matches)}")
        return matches
    
    @staticmethod
    def _parse_single_match(m, series_name):
        info = m.get('matchInfo', {}) or {}
        score = m.get('matchScore', {}) or {}
        
        team1 = info.get('team1', {}) or {}
        team2 = info.get('team2', {}) or {}
        
        t1_score_data = score.get('team1Score', {}) or {}
        t2_score_data = score.get('team2Score', {}) or {}
        
        t1_inngs = t1_score_data.get('inngs1', {}) or {}
        t2_inngs = t2_score_data.get('inngs1', {}) or {}
        
        if t1_score_data.get('inngs2'):
            t1_inngs = t1_score_data.get('inngs2', {}) or t1_inngs
        if t2_score_data.get('inngs2'):
            t2_inngs = t2_score_data.get('inngs2', {}) or t2_inngs
        
        team1_id = team1.get('imageId', 0)
        team2_id = team2.get('imageId', 0)
        
        return {
            'match_id': str(info.get('matchId', '')),
            'series_name': series_name,
            'match_desc': info.get('matchDesc', '') or '',
            'match_format': info.get('matchFormat', '') or '',
            'team1_name': team1.get('teamName', '') or '',
            'team1_short': team1.get('teamSName', '') or '',
            'team1_flag': f"https://static.cricbuzz.com/a/img/v1/24x18/i1/c{team1_id}/flag.jpg" if team1_id else '',
            'team1_score': str(t1_inngs.get('runs', '')) if t1_inngs else '',
            'team1_wickets': str(t1_inngs.get('wickets', '')) if t1_inngs else '',
            'team1_overs': str(t1_inngs.get('overs', '')) if t1_inngs else '',
            'team2_name': team2.get('teamName', '') or '',
            'team2_short': team2.get('teamSName', '') or '',
            'team2_flag': f"https://static.cricbuzz.com/a/img/v1/24x18/i1/c{team2_id}/flag.jpg" if team2_id else '',
            'team2_score': str(t2_inngs.get('runs', '')) if t2_inngs else '',
            'team2_wickets': str(t2_inngs.get('wickets', '')) if t2_inngs else '',
            'team2_overs': str(t2_inngs.get('overs', '')) if t2_inngs else '',
            'status': CricbuzzAPI._get_status(info.get('state', '')),
            'state': info.get('state', '') or '',
            'status_text': info.get('status', '') or '',
            'venue': (info.get('venueInfo', {}) or {}).get('ground', '') or '',
            'start_time': int(info.get('startDate', 0) or 0),
        }
    
    @staticmethod
    def _get_status(state):
        state = (state or '').lower()
        if any(x in state for x in ['live', 'inprogress', 'in progress', 'stump', 'lunch', 'tea', 'innings break', 'drinks']):
            return 'live'
        elif any(x in state for x in ['complete', 'ended', 'abandon', 'cancel', 'delay']):
            return 'completed'
        elif any(x in state for x in ['preview', 'upcoming', 'scheduled']):
            return 'upcoming'
        return 'upcoming'
