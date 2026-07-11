"""
Cricbuzz API Wrapper (RapidAPI - Unofficial Cricbuzz)
Uses the correct endpoints for this specific API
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
        """Safe GET with retry"""
        for attempt in range(max_retries):
            try:
                logger.info(f"🏏 API Call: {url}")
                r = requests.get(url, headers=CricbuzzAPI._headers(api_key), timeout=timeout)
                logger.info(f"🏏 Status: {r.status_code} | Length: {len(r.text)}")
                
                if r.status_code == 200:
                    try:
                        return r.json()
                    except Exception as e:
                        logger.error(f"🏏 JSON error: {e}")
                        return None
                elif r.status_code == 429:
                    logger.warning("🏏 Rate limit")
                    time.sleep(3)
                    continue
                else:
                    logger.error(f"🏏 Error {r.status_code}: {r.text[:300]}")
                    return None
            except Exception as e:
                logger.error(f"🏏 Exception: {e}")
                if attempt < max_retries - 1:
                    time.sleep(2)
        return None
    
    @staticmethod
    def get_live_matches(api_key):
        """Get live matches using matches-list endpoint"""
        if not api_key:
            return []
        # Try different endpoint variations
        endpoints_to_try = [
            "/matches/list?matchState=live",
            "/matches/get-live",
            "/schedule/live",
            "/matches/v1/live-scores",
        ]
        for endpoint in endpoints_to_try:
            data = CricbuzzAPI._safe_get(f"{BASE_URL}{endpoint}", api_key)
            if data:
                parsed = CricbuzzAPI._parse_matches(data)
                if parsed:
                    logger.info(f"🏏 SUCCESS with {endpoint}: {len(parsed)} matches")
                    return parsed
        return []
    
    @staticmethod
    def get_upcoming_matches(api_key):
        if not api_key:
            return []
        endpoints_to_try = [
            "/matches/list?matchState=upcoming",
            "/matches/get-upcoming",
            "/schedule/upcoming",
            "/matches/v1/upcoming-matches",
        ]
        for endpoint in endpoints_to_try:
            data = CricbuzzAPI._safe_get(f"{BASE_URL}{endpoint}", api_key)
            if data:
                parsed = CricbuzzAPI._parse_matches(data)
                if parsed:
                    logger.info(f"🏏 SUCCESS with {endpoint}: {len(parsed)} matches")
                    return parsed
        return []
    
    @staticmethod
    def get_recent_matches(api_key):
        if not api_key:
            return []
        endpoints_to_try = [
            "/matches/list?matchState=recent",
            "/matches/get-recent",
            "/schedule/recent",
            "/matches/v1/recent-matches",
        ]
        for endpoint in endpoints_to_try:
            data = CricbuzzAPI._safe_get(f"{BASE_URL}{endpoint}", api_key)
            if data:
                parsed = CricbuzzAPI._parse_matches(data)
                if parsed:
                    logger.info(f"🏏 SUCCESS with {endpoint}: {len(parsed)} matches")
                    return parsed
        return []
    
    @staticmethod
    def get_match_info(api_key, match_id):
        if not api_key or not match_id:
            return None
        return CricbuzzAPI._safe_get(f"{BASE_URL}/matches/get-info?matchId={match_id}", api_key)
    
    @staticmethod
    def _parse_matches(data):
        """Parse ANY response format from Cricbuzz-like APIs"""
        matches = []
        if not data:
            return matches
        
        try:
            # Try Format 1: typeMatches (original)
            if isinstance(data, dict) and 'typeMatches' in data:
                for type_match in data.get('typeMatches', []) or []:
                    series_matches = type_match.get('seriesMatches', []) or []
                    for series in series_matches:
                        series_data = series.get('seriesAdWrapper', {})
                        if not series_data:
                            continue
                        series_name = series_data.get('seriesName', '') or ''
                        for m in series_data.get('matches', []) or []:
                            try:
                                parsed = CricbuzzAPI._parse_single_match(m, series_name)
                                if parsed and parsed.get('match_id'):
                                    matches.append(parsed)
                            except Exception:
                                continue
            
            # Try Format 2: matches array directly
            elif isinstance(data, dict) and 'matches' in data:
                for m in data.get('matches', []) or []:
                    try:
                        parsed = CricbuzzAPI._parse_single_match(m, m.get('seriesName', ''))
                        if parsed and parsed.get('match_id'):
                            matches.append(parsed)
                    except Exception:
                        continue
            
            # Try Format 3: data array
            elif isinstance(data, dict) and 'data' in data:
                items = data.get('data', [])
                if isinstance(items, list):
                    for m in items:
                        try:
                            parsed = CricbuzzAPI._parse_single_match(m, m.get('seriesName', ''))
                            if parsed and parsed.get('match_id'):
                                matches.append(parsed)
                        except Exception:
                            continue
            
            # Try Format 4: direct array
            elif isinstance(data, list):
                for m in data:
                    try:
                        parsed = CricbuzzAPI._parse_single_match(m, m.get('seriesName', ''))
                        if parsed and parsed.get('match_id'):
                            matches.append(parsed)
                    except Exception:
                        continue
                        
        except Exception as e:
            logger.error(f"🏏 _parse_matches error: {e}")
        
        logger.info(f"🏏 Total parsed: {len(matches)}")
        return matches
    
    @staticmethod
    def _parse_single_match(m, series_name=''):
        """Parse single match - handles multiple field name variations"""
        # Try to get matchInfo, or use m directly
        info = m.get('matchInfo', m) if isinstance(m, dict) else {}
        score = m.get('matchScore', {}) or {}
        
        team1 = info.get('team1', {}) or {}
        team2 = info.get('team2', {}) or {}
        
        # Scores
        t1_score_data = score.get('team1Score', {}) or {}
        t2_score_data = score.get('team2Score', {}) or {}
        t1_inngs = t1_score_data.get('inngs1', {}) or {}
        t2_inngs = t2_score_data.get('inngs1', {}) or {}
        if t1_score_data.get('inngs2'):
            t1_inngs = t1_score_data.get('inngs2', {}) or t1_inngs
        if t2_score_data.get('inngs2'):
            t2_inngs = t2_score_data.get('inngs2', {}) or t2_inngs
        
        team1_id = team1.get('imageId', 0) or team1.get('teamId', 0)
        team2_id = team2.get('imageId', 0) or team2.get('teamId', 0)
        
        match_id = str(info.get('matchId', '') or info.get('id', '') or m.get('matchId', '') or m.get('id', ''))
        
        return {
            'match_id': match_id,
            'series_name': series_name or info.get('seriesName', '') or '',
            'match_desc': info.get('matchDesc', '') or info.get('matchDescription', '') or '',
            'match_format': info.get('matchFormat', '') or info.get('format', '') or '',
            'team1_name': team1.get('teamName', '') or team1.get('name', '') or '',
            'team1_short': team1.get('teamSName', '') or team1.get('shortName', '') or team1.get('teamCode', '') or '',
            'team1_flag': f"https://static.cricbuzz.com/a/img/v1/24x18/i1/c{team1_id}/flag.jpg" if team1_id else '',
            'team1_score': str(t1_inngs.get('runs', '') if t1_inngs else ''),
            'team1_wickets': str(t1_inngs.get('wickets', '') if t1_inngs else ''),
            'team1_overs': str(t1_inngs.get('overs', '') if t1_inngs else ''),
            'team2_name': team2.get('teamName', '') or team2.get('name', '') or '',
            'team2_short': team2.get('teamSName', '') or team2.get('shortName', '') or team2.get('teamCode', '') or '',
            'team2_flag': f"https://static.cricbuzz.com/a/img/v1/24x18/i1/c{team2_id}/flag.jpg" if team2_id else '',
            'team2_score': str(t2_inngs.get('runs', '') if t2_inngs else ''),
            'team2_wickets': str(t2_inngs.get('wickets', '') if t2_inngs else ''),
            'team2_overs': str(t2_inngs.get('overs', '') if t2_inngs else ''),
            'status': CricbuzzAPI._get_status(info.get('state', '') or info.get('status', '')),
            'state': info.get('state', '') or '',
            'status_text': info.get('status', '') or info.get('statusText', '') or '',
            'venue': (info.get('venueInfo', {}) or {}).get('ground', '') or info.get('venue', '') or '',
            'start_time': int(info.get('startDate', 0) or info.get('startTime', 0) or 0),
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
