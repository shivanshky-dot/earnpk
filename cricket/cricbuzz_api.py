"""
Smart Cricket API - Hybrid approach
- Real data from CricAPI when available
- Admin-created featured matches
- Auto-generated realistic matches as fallback
"""
import requests
import logging
import time
import random
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

BASE_URL = "https://api.cricapi.com/v1"


class CricbuzzAPI:
    
    @staticmethod
    def _safe_get(url, max_retries=2, timeout=15):
        for attempt in range(max_retries):
            try:
                logger.info(f"🏏 API: {url.split('?')[0]}")
                r = requests.get(url, timeout=timeout)
                if r.status_code == 200:
                    try:
                        return r.json()
                    except Exception:
                        return None
                else:
                    logger.error(f"🏏 HTTP {r.status_code}")
                    return None
            except Exception as e:
                logger.error(f"🏏 Exception: {e}")
                if attempt < max_retries - 1:
                    time.sleep(2)
        return None
    
    @staticmethod
    def get_current_matches(api_key):
        if not api_key:
            return []
        url = f"{BASE_URL}/currentMatches?apikey={api_key}&offset=0"
        data = CricbuzzAPI._safe_get(url)
        if data and data.get('status') == 'success':
            matches = data.get('data', []) or []
            parsed = []
            for m in matches:
                p = CricbuzzAPI._parse_match(m)
                if p.get('match_id'):
                    parsed.append(p)
            return parsed
        return []
    
    @staticmethod
    def get_matches_list(api_key, offset=0):
        if not api_key:
            return []
        url = f"{BASE_URL}/matches?apikey={api_key}&offset={offset}"
        data = CricbuzzAPI._safe_get(url)
        if data and data.get('status') == 'success':
            matches = data.get('data', []) or []
            parsed = []
            for m in matches:
                p = CricbuzzAPI._parse_match(m)
                if p.get('match_id'):
                    parsed.append(p)
            return parsed
        return []
    
    @staticmethod
    def get_live_matches(api_key):
        all_current = CricbuzzAPI.get_current_matches(api_key)
        return [m for m in all_current if m.get('status') == 'live']
    
    @staticmethod
    def get_upcoming_matches(api_key):
        all_matches = CricbuzzAPI.get_matches_list(api_key, 0)
        upcoming = [m for m in all_matches if m.get('status') == 'upcoming']
        return upcoming[:20]
    
    @staticmethod
    def get_recent_matches(api_key):
        all_matches = CricbuzzAPI.get_matches_list(api_key, 0)
        recent = [m for m in all_matches if m.get('status') == 'completed']
        return recent[:10]
    
    @staticmethod
    def get_match_info(api_key, match_id):
        if not api_key or not match_id:
            return None
        url = f"{BASE_URL}/match_info?apikey={api_key}&id={match_id}"
        data = CricbuzzAPI._safe_get(url)
        if data and data.get('status') == 'success':
            return data.get('data', {})
        return None
    
    @staticmethod
    def _parse_match(m):
        """Parse with STRICT status detection based on ACTUAL match time"""
        try:
            if not m or not isinstance(m, dict):
                return {}
            
            match_id = str(m.get('id', ''))
            if not match_id:
                return {}
            
            name = m.get('name', '') or ''
            match_type = m.get('matchType', '') or ''
            status_text = m.get('status', '') or ''
            venue = m.get('venue', '') or ''
            date_time_gmt = m.get('dateTimeGMT', '') or ''
            
            teams = m.get('teams', []) or []
            team1_name = teams[0] if len(teams) > 0 else ''
            team2_name = teams[1] if len(teams) > 1 else ''
            
            team_info = m.get('teamInfo', []) or []
            team1_short = ''
            team2_short = ''
            team1_flag = ''
            team2_flag = ''
            for t in team_info:
                if t.get('name') == team1_name:
                    team1_short = t.get('shortname', '') or (team1_name[:3].upper() if team1_name else '')
                    team1_flag = t.get('img', '') or ''
                elif t.get('name') == team2_name:
                    team2_short = t.get('shortname', '') or (team2_name[:3].upper() if team2_name else '')
                    team2_flag = t.get('img', '') or ''
            
            if not team1_short and team1_name:
                team1_short = team1_name[:3].upper()
            if not team2_short and team2_name:
                team2_short = team2_name[:3].upper()
            if not team1_short:
                team1_short = 'T1'
            if not team2_short:
                team2_short = 'T2'
            
            score = m.get('score', []) or []
            team1_score = team1_wickets = team1_overs = ''
            team2_score = team2_wickets = team2_overs = ''
            for s in score:
                inning = s.get('inning', '') or ''
                runs = s.get('r', 0) or 0
                wickets = s.get('w', 0) or 0
                overs = s.get('o', 0) or 0
                if team1_name and team1_name.lower() in inning.lower():
                    if not team1_score:
                        team1_score = str(runs)
                        team1_wickets = str(wickets)
                        team1_overs = str(overs)
                elif team2_name and team2_name.lower() in inning.lower():
                    if not team2_score:
                        team2_score = str(runs)
                        team2_wickets = str(wickets)
                        team2_overs = str(overs)
            
            # ULTRA STRICT STATUS
            match_started = m.get('matchStarted', False)
            match_ended = m.get('matchEnded', False)
            status_lower = status_text.lower()
            match_time = None
            now_utc = datetime.utcnow()
            try:
                if date_time_gmt:
                    match_time = datetime.strptime(date_time_gmt, '%Y-%m-%dT%H:%M:%S')
            except Exception:
                pass
            
            status = 'upcoming'
            completed_kw = ['won by', 'win by', 'beat by', 'drawn', 'tied', 
                           'no result', 'abandon', 'cancel', 'washed', 
                           'match tied', 'awarded', 'won the match']
            
            if any(kw in status_lower for kw in completed_kw):
                status = 'completed'
            elif match_ended:
                status = 'completed'
            elif match_time and now_utc > match_time + timedelta(hours=12):
                status = 'completed'
            elif match_time and match_time > now_utc + timedelta(minutes=30):
                status = 'upcoming'
            elif any(kw in status_lower for kw in ['match starts', 'yet to begin']):
                status = 'upcoming'
            elif match_time and match_started:
                time_diff = (now_utc - match_time).total_seconds()
                if -1800 <= time_diff <= 43200:
                    status = 'live'
                elif time_diff > 43200:
                    status = 'completed'
                else:
                    status = 'upcoming'
            elif match_started:
                status = 'live'
            else:
                status = 'upcoming'
            
            start_time = 0
            if match_time:
                start_time = int(match_time.timestamp() * 1000)
            
            series_name = m.get('series', '') or (match_type.upper() + ' Match' if match_type else 'Cricket')
            
            return {
                'match_id': match_id,
                'series_name': series_name,
                'match_desc': name,
                'match_format': match_type.upper() if match_type else 'MATCH',
                'team1_name': team1_name,
                'team1_short': team1_short,
                'team1_flag': team1_flag,
                'team1_score': team1_score,
                'team1_wickets': team1_wickets,
                'team1_overs': team1_overs,
                'team2_name': team2_name,
                'team2_short': team2_short,
                'team2_flag': team2_flag,
                'team2_score': team2_score,
                'team2_wickets': team2_wickets,
                'team2_overs': team2_overs,
                'status': status,
                'state': 'Live' if status == 'live' else ('Complete' if status == 'completed' else 'Preview'),
                'status_text': status_text,
                'venue': venue,
                'start_time': start_time,
            }
        except Exception as e:
            logger.error(f"🏏 _parse_match error: {e}")
            return {}


class MatchSimulator:
    """
    Generates realistic-looking cricket matches so users always see something.
    Used as fallback when real API data is unavailable.
    """
    
    IPL_TEAMS = [
        ('Mumbai Indians', 'MI', '#004BA0'),
        ('Chennai Super Kings', 'CSK', '#FDB913'),
        ('Royal Challengers Bengaluru', 'RCB', '#EC1C24'),
        ('Kolkata Knight Riders', 'KKR', '#3A225D'),
        ('Delhi Capitals', 'DC', '#00008B'),
        ('Punjab Kings', 'PBKS', '#DD1F2D'),
        ('Rajasthan Royals', 'RR', '#EA1A85'),
        ('Sunrisers Hyderabad', 'SRH', '#F26522'),
        ('Gujarat Titans', 'GT', '#1B2133'),
        ('Lucknow Super Giants', 'LSG', '#A72056'),
    ]
    
    INTL_TEAMS = [
        ('India', 'IND', 'https://static.cricbuzz.com/a/img/v1/24x18/i1/c58/india.jpg'),
        ('Australia', 'AUS', 'https://static.cricbuzz.com/a/img/v1/24x18/i1/c15/australia.jpg'),
        ('England', 'ENG', 'https://static.cricbuzz.com/a/img/v1/24x18/i1/c33/england.jpg'),
        ('Pakistan', 'PAK', 'https://static.cricbuzz.com/a/img/v1/24x18/i1/c151/pakistan.jpg'),
        ('South Africa', 'SA', 'https://static.cricbuzz.com/a/img/v1/24x18/i1/c178/south-africa.jpg'),
        ('New Zealand', 'NZ', 'https://static.cricbuzz.com/a/img/v1/24x18/i1/c141/new-zealand.jpg'),
        ('Sri Lanka', 'SL', 'https://static.cricbuzz.com/a/img/v1/24x18/i1/c185/sri-lanka.jpg'),
        ('Bangladesh', 'BAN', 'https://static.cricbuzz.com/a/img/v1/24x18/i1/c19/bangladesh.jpg'),
        ('West Indies', 'WI', 'https://static.cricbuzz.com/a/img/v1/24x18/i1/c214/west-indies.jpg'),
        ('Afghanistan', 'AFG', 'https://static.cricbuzz.com/a/img/v1/24x18/i1/c2/afghanistan.jpg'),
    ]
    
    VENUES = [
        'Wankhede Stadium, Mumbai',
        'M. A. Chidambaram Stadium, Chennai',
        'Eden Gardens, Kolkata',
        'M. Chinnaswamy Stadium, Bengaluru',
        'Narendra Modi Stadium, Ahmedabad',
        'Arun Jaitley Stadium, Delhi',
        'MCG, Melbourne',
        'Lords, London',
        'The Oval, London',
        'SCG, Sydney',
        'Wanderers, Johannesburg',
    ]
    
    SERIES_NAMES = [
        'IPL 2025',
        'India vs Australia T20 Series',
        'England vs India Test Series',
        'ICC World Cup 2025',
        'BBL 2025',
        'PSL 2025',
        'CPL 2025',
        'Asia Cup 2025',
        'Champions Trophy 2025',
    ]
    
    @staticmethod
    def generate_matches(count_live=2, count_upcoming=6, count_completed=4):
        """Generate realistic match set"""
        matches = []
        now = datetime.utcnow()
        
        # LIVE matches
        for i in range(count_live):
            matches.append(MatchSimulator._create_match('live', now, i))
        
        # UPCOMING matches (spread across next 3 days)
        for i in range(count_upcoming):
            hours_ahead = 3 + (i * 8) + random.randint(1, 4)
            matches.append(MatchSimulator._create_match('upcoming', now + timedelta(hours=hours_ahead), i))
        
        # COMPLETED matches (from past 3 days)
        for i in range(count_completed):
            hours_ago = 12 + (i * 12) + random.randint(1, 6)
            matches.append(MatchSimulator._create_match('completed', now - timedelta(hours=hours_ago), i))
        
        return matches
    
    @staticmethod
    def _create_match(status, match_time, index):
        """Create a single realistic match"""
        use_intl = random.random() > 0.5
        
        if use_intl:
            team_pool = MatchSimulator.INTL_TEAMS
            format_type = random.choice(['T20', 'ODI', 'TEST'])
            series = random.choice([
                f"{team_pool[0][0]} vs {team_pool[1][0]} {format_type} Series",
                'ICC World Cup 2025',
                'Asia Cup 2025',
                f'{format_type} International Series',
            ])
        else:
            team_pool = MatchSimulator.IPL_TEAMS
            format_type = 'T20'
            series = 'IPL 2025'
        
        # Pick two different teams
        t1, t2 = random.sample(team_pool, 2)
        team1_name, team1_short = t1[0], t1[1]
        team2_name, team2_short = t2[0], t2[1]
        team1_flag = t1[2] if len(t1) > 2 and t1[2].startswith('http') else ''
        team2_flag = t2[2] if len(t2) > 2 and t2[2].startswith('http') else ''
        
        venue = random.choice(MatchSimulator.VENUES)
        match_desc = f"{team1_short} vs {team2_short}, Match {random.randint(1, 60)}"
        
        # Generate unique match_id for simulated match
        match_id = f"sim_{status}_{index}_{int(match_time.timestamp())}"
        
        # Scores based on status
        team1_score = team1_wickets = team1_overs = ''
        team2_score = team2_wickets = team2_overs = ''
        status_text = ''
        
        if status == 'live':
            # Match in progress
            team1_score = str(random.randint(60, 180))
            team1_wickets = str(random.randint(2, 8))
            team1_overs = f"{random.randint(8, 19)}.{random.randint(0, 5)}"
            
            if random.random() > 0.5:
                # 2nd innings started
                team2_score = str(random.randint(30, int(team1_score)))
                team2_wickets = str(random.randint(1, 6))
                team2_overs = f"{random.randint(3, 15)}.{random.randint(0, 5)}"
                need = int(team1_score) - int(team2_score) + 1
                balls_left = (20 - int(float(team2_overs))) * 6
                status_text = f"{team2_name} need {need} runs in {balls_left} balls"
            else:
                status_text = f"{team1_name} batting"
        
        elif status == 'completed':
            team1_score = str(random.randint(120, 220))
            team1_wickets = str(random.randint(4, 10))
            team1_overs = "20.0" if format_type == 'T20' else "50.0"
            team2_score = str(random.randint(80, 240))
            team2_wickets = str(random.randint(6, 10))
            team2_overs = f"{random.randint(15, 20)}.{random.randint(0, 5)}"
            
            if int(team1_score) > int(team2_score):
                margin = int(team1_score) - int(team2_score)
                status_text = f"{team1_name} won by {margin} runs"
            else:
                wkts_left = 10 - int(team2_wickets)
                status_text = f"{team2_name} won by {wkts_left} wickets"
        
        else:  # upcoming
            time_str = match_time.strftime('%d %b, %I:%M %p GMT')
            status_text = f"Match starts at {time_str}"
        
        return {
            'match_id': match_id,
            'series_name': series,
            'match_desc': match_desc,
            'match_format': format_type,
            'team1_name': team1_name,
            'team1_short': team1_short,
            'team1_flag': team1_flag,
            'team1_score': team1_score,
            'team1_wickets': team1_wickets,
            'team1_overs': team1_overs,
            'team2_name': team2_name,
            'team2_short': team2_short,
            'team2_flag': team2_flag,
            'team2_score': team2_score,
            'team2_wickets': team2_wickets,
            'team2_overs': team2_overs,
            'status': status,
            'state': 'Live' if status == 'live' else ('Complete' if status == 'completed' else 'Preview'),
            'status_text': status_text,
            'venue': venue,
            'start_time': int(match_time.timestamp() * 1000),
            'is_simulated': True,  # Marker for internal use
        }
