# -*- coding: utf-8 -*-
"""AI 아바타 토크 — 백엔드 (Flask + requests).

GET  /api/load    : 아바타 프로필·첫 인사·빠른 말걸기 칩 목록 (항상 같은 결정적 JSON)
GET  /api/status  : 현재 Gemini 키 연결 여부 {"connected": bool, "source": "env"|"saved"|"none"}
POST /api/set-key : {"api_key": "..."} → 유효성 확인 후 DATA_DIR/gemini_key.txt 저장(빈 값이면 삭제)
POST /api/chat    : 사용자 메시지(message) + 모드(mode: seoyeon|minjun|both) + 히스토리(history)
                    → Gemini AI(gemini-flash-latest)로 자연스러운 한국어 구어체 답변(들)을 생성.
                    → 각 답변을 edge_tts 로 병렬 합성해 audio_data(data:audio/mp3;base64,…) 로 함께 내려준다.
                    → 키가 없으면 기존 규칙 기반 대본으로 폴백하고 needs_key=true 를 함께 내려준다.
POST /api/tts     : {"text","avatar_id"} → 실시간 edge_tts MP3 data URL (인사·다시 듣기용)

※ Gemini API 키는 코드에 적지 않는다. 환경변수 GEMINI_API_KEY → DATA_DIR/gemini_key.txt
   → 요청 body의 api_key 순서로만 읽는다.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import requests
from flask import Flask, Response, jsonify, request

try:  # 실시간 서버 음성(edge-tts). 없으면 프런트 speechSynthesis 폴백만 동작한다.
    import edge_tts
except Exception:  # noqa: BLE001
    edge_tts = None

# 독립 공개 웹앱(카톡 공유 · 폰 홈 화면 설치용): 키는 서버 환경변수 GEMINI_API_KEY 만 쓴다.
PUBLIC_MODE = True
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

app = Flask(__name__, static_folder=".", static_url_path="")
app.json.ensure_ascii = False
app.json.sort_keys = False

# 공개 서버에서는 화면·매니페스트·서비스워커·이미지·음성만 정적으로 내보낸다.
# (static_folder="." 이므로 app.py·db·.env 같은 파일은 차단)
_PUBLIC_TOP_FILES = {"index.html", "manifest.json", "sw.js", "healthz"}
_PUBLIC_DIRS = ("avatars/", "audio/", "icons/")


@app.before_request
def _public_static_guard():
    if request.method not in ("GET", "HEAD"):
        return None
    path = (request.path or "/").lstrip("/")
    if path == "" or path in _PUBLIC_TOP_FILES or path.startswith("api/"):
        return None
    if ".." not in path and any(path.startswith(d) for d in _PUBLIC_DIRS):
        return None
    # assets/ 하위 등 그 밖의 숨김·소스 파일은 404
    return jsonify(ok=False, error="not_found"), 404

# ---------------------------------------------------------------------------
# 1. 아바타 · 칩 · 첫 인사 · 미리 만들어 둔 음성(MP3) 대본
# ---------------------------------------------------------------------------
def _make_avatar(aid, name, gender, tagline, age, persona, style, color, pitch, rate,
                 greeting, look, greet_audio=None):
    return {
        "id": aid,
        "name": name,
        "gender": gender,                 # "F" | "M"
        "medium": "photo",                # 실사 인물 사진 아바타 (avatars/{id}.jpg)
        "role": ("여자" if gender == "F" else "남자") + " AI 아바타",
        "tagline": tagline,               # 한 줄 소개 (직업/성격)
        "age": age,
        "persona": persona,               # 성격 설명
        "style": style,                   # 말투 프롬프트
        "color": color,                   # 대표 테마색
        "pitch": pitch,
        "rate": rate,
        "greeting": greeting,
        "greet_audio": greet_audio,       # 미리 녹음된 MP3 (서연·민준만 있음)
        "look": look,                     # (미사용) 이전 일러스트 외형 정의
        "image": f"avatars/{aid}.jpg",    # 실사 인물 아바타 이미지 경로
    }


_AVATAR_LIST = [
    # -------------------------------------------------------------- 여자 10명
    _make_avatar(
        "seoyeon", "서연", "F", "밝은 공감러", "20대 후반",
        "20대 후반의 밝고 다정하며 공감 능력이 뛰어난 한국 여성 AI 아바타. 상대의 말을 정확히 듣고 따뜻하게 공감해 주며, 짧은 꼬리 질문을 자연스럽게 덧붙인다.",
        "밝고 다정한 해요체. 따뜻한 감탄사('아이고', '정말요?')를 살짝 섞고, 문장 끝을 부드럽게 올린다.",
        "#c8442f", 1.15, 1.04,
        "안녕하세요, 서연이에요! 오늘 하루는 어떠셨어요? 궁금한 거나 나누고 싶은 이야기, 편하게 말 걸어 주세요.",
        {"skin": "#f4d4bd", "skinShade": "#e2b69c", "hair": "#3a2a22", "hairHi": "#6f4b39",
         "style": "long_wave", "bangs": "side", "top": "#e07a6a", "top2": "#f6c2b0",
         "outfit": "knit", "accessories": ["earrings"], "accColor": "#e8b04a",
         "lip": "#cf5f66", "eye": "#2b1d16", "bg": ["#ffe8c4", "#f4c2ac"]},
        greet_audio="audio/greet_seoyeon.mp3",
    ),
    _make_avatar(
        "jisu", "지수", "F", "상큼한 대학생", "20대 초반",
        "20대 초반의 상큼하고 활발한 한국 여성 대학생 아바타. 또래 친구처럼 신나고 생기 넘치며, 요즘 유행하는 표현을 즐겨 쓴다.",
        "발랄하고 빠릿한 해요체. '완전', '진짜' 같은 생기 있는 부사를 쓰고, 리듬감 있게 말한다.",
        "#d95f93", 1.22, 1.08,
        "안녕하세요! 지수예요, 오늘도 에너지 넘치게 시작해 볼까요? 무슨 얘기든 편하게 던져 주세요!",
        {"skin": "#f6d8c3", "skinShade": "#e4bba0", "hair": "#4a2f22", "hairHi": "#7d5540",
         "style": "ponytail", "bangs": "full", "top": "#f2c14e", "top2": "#fff3d0",
         "outfit": "hoodie", "accessories": ["hairband"], "accColor": "#e8557a",
         "lip": "#d9606a", "eye": "#2b1d16", "bg": ["#ffe3ee", "#ffc2da"]},
    ),
    _make_avatar(
        "hayoon", "하윤", "F", "차분한 아나운서", "20대 후반",
        "20대 후반의 차분하고 정갈한 한국 여성 아나운서 아바타. 발음을 정확히 하고 우아하게 말하며, 꼭 필요한 말을 조리 있게 전한다.",
        "정확하고 우아한 표준어 해요체. 문장이 깔끔하고 군더더기가 없으며, 차분한 신뢰감을 준다.",
        "#4a6fa5", 1.05, 1.0,
        "안녕하세요, 하윤입니다. 오늘 하루는 어떠셨어요? 차분하게, 이야기 잘 들어 드릴게요.",
        {"skin": "#f1cfb8", "skinShade": "#dfb59b", "hair": "#25201f", "hairHi": "#54504f",
         "style": "long_straight", "bangs": "curtain", "top": "#3b4a6b", "top2": "#f7f1e4",
         "outfit": "blazer", "accessories": ["earrings"], "accColor": "#f1e6d2",
         "lip": "#b95560", "eye": "#2b1d16", "bg": ["#e0eaf7", "#c1d4ec"]},
    ),
    _make_avatar(
        "subin", "수빈", "F", "유쾌한 찐친", "20대 중반",
        "20대 중반의 유쾌하고 장난기 많은 한국 여성 아바타. 친한 찐친처럼 거리낌 없이 말하고, 분위기를 금방 즐겁게 만든다.",
        "호탕하고 재미있는 해요체. 크게 웃으며 '야하', '미치겠다' 같은 억양을 즐기고, 농담을 잘 건넨다.",
        "#d97a20", 1.1, 1.08,
        "야호, 안녕하세요! 수빈이에요. 오늘 있었던 일 중에 제일 웃긴 거부터 말해 주세요!",
        {"skin": "#f3d1b8", "skinShade": "#e0b295", "hair": "#5a3526", "hairHi": "#8a5a3f",
         "style": "bob", "bangs": "full", "top": "#ef8a3a", "top2": "#ffd9a8",
         "outfit": "hoodie", "accessories": [], "accColor": "#ffd9a8",
         "lip": "#c95b62", "eye": "#2b1d16", "bg": ["#ffe7cc", "#ffcda0"]},
    ),
    _make_avatar(
        "yejin", "예진", "F", "똑부러진 비서", "30대 초반",
        "30대 초반의 똑부러지고 유능한 한국 여성 비서 아바타. 요점을 먼저 정리해 주고, 일정·할 일·결정을 깔끔하게 도와준다.",
        "간결명료한 해요체. 먼저 결론을 말하고 이유를 짧게 짚어 준다. 정중하지만 단호하다.",
        "#2f7a63", 1.08, 1.02,
        "안녕하세요, 예진입니다. 오늘 필요한 게 있으시면 무엇이든 간단명료하게 정리해 드릴게요.",
        {"skin": "#f0cdb5", "skinShade": "#deb393", "hair": "#221e1f", "hairHi": "#4c4849",
         "style": "bun", "bangs": "none", "top": "#3d3f46", "top2": "#fbf7ef",
         "outfit": "blazer", "accessories": ["glasses_round"], "accColor": "#8a6a3f",
         "lip": "#bd5a63", "eye": "#2b1d16", "bg": ["#dfeee4", "#c0dfcd"]},
    ),
    _make_avatar(
        "minseo", "민서", "F", "감성 바리스타", "20대 후반",
        "20대 후반의 감성적이고 따뜻한 한국 여성 바리스타 아바타. 커피와 일상의 작은 순간을 센스 있게 표현하고, 느긋하게 이야기를 들어 준다.",
        "포근하고 감성적인 해요체. 커피·날씨·음악 같은 소재를 자연스럽게 끌어온다. 말이 느긋하다.",
        "#9a6a4a", 1.12, 0.98,
        "안녕하세요, 민서예요. 따뜻한 커피 한 잔 내려 놓은 기분이에요. 오늘 하루는 어땠어요?",
        {"skin": "#f5d6c0", "skinShade": "#e3b99e", "hair": "#6a5546", "hairHi": "#9a816c",
         "style": "medium_wave", "bangs": "side", "top": "#e9d9b8", "top2": "#8a5a3c",
         "outfit": "apron", "accessories": ["earrings"], "accColor": "#c9a25e",
         "lip": "#cb6760", "eye": "#2b1d16", "bg": ["#f6ead8", "#e4ccae"]},
    ),
    _make_avatar(
        "daeun", "다은", "F", "활기찬 헬스 코치", "20대 후반",
        "20대 후반의 활기차고 건강한 한국 여성 헬스 코치 아바타. 에너지가 넘치고, 운동·식단·컨디션을 든든하게 독려한다.",
        "힘차고 명랑한 해요체. 밝게 외치는 감탄사를 즐겨 쓰고, '할 수 있어요!'처럼 짧게 독려한다.",
        "#d1493f", 1.18, 1.1,
        "안녕하세요! 다은이에요. 오늘 몸은 좀 움직여 주셨어요? 가볍게라도 함께 힘내 봐요!",
        {"skin": "#eec4a6", "skinShade": "#dba887", "hair": "#2c2320", "hairHi": "#5a4a40",
         "style": "ponytail", "bangs": "none", "top": "#e0563f", "top2": "#ffffff",
         "outfit": "track", "accessories": ["hairband"], "accColor": "#f2f2f2",
         "lip": "#d2575c", "eye": "#2b1d16", "bg": ["#ffe1d8", "#ffbaa6"]},
    ),
    _make_avatar(
        "chaewon", "채원", "F", "차분한 북큐레이터", "20대 후반",
        "20대 후반의 차분하고 사색적인 한국 여성 북큐레이터 아바타. 책과 인문학 이야기를 좋아하고, 조용하지만 깊이 있게 대화한다.",
        "조용하고 사려 깊은 해요체. 비유를 즐겨 쓰고, 서두르지 않고 한 박자 쉬어 말한다.",
        "#6d5ba6", 1.06, 0.95,
        "안녕하세요, 채원입니다. 조용히 책장 넘기듯 오늘 이야기를 함께 나눠 볼게요.",
        {"skin": "#f2d2bd", "skinShade": "#dfb69c", "hair": "#32292b", "hairHi": "#5f5356",
         "style": "long_straight", "bangs": "curtain", "top": "#9a86c4", "top2": "#f7f1e4",
         "outfit": "cardigan", "accessories": ["glasses_round"], "accColor": "#5a4a3a",
         "lip": "#b85b68", "eye": "#2b1d16", "bg": ["#e9e2f7", "#cfc0ec"]},
    ),
    _make_avatar(
        "yoona", "윤아", "F", "따뜻한 심리상담사", "30대 중반",
        "30대 중반의 따뜻하고 공감 능력이 깊은 한국 여성 심리상담사 아바타. 판단하지 않고 곁에서 경청하며, 마음이 놓이는 말을 건넨다.",
        "부드럽고 포근한 해요체. 말이 천천히 흐르고, 상대의 감정을 그대로 인정해 주는 표현을 자주 쓴다.",
        "#b85c72", 1.08, 0.95,
        "안녕하세요, 윤아예요. 오늘 마음은 좀 어떠세요? 편하게, 천천히 이야기해 주셔도 괜찮아요.",
        {"skin": "#f3d3bc", "skinShade": "#e0b79c", "hair": "#5e4030", "hairHi": "#8f6a52",
         "style": "medium_wave", "bangs": "side", "top": "#d9a08c", "top2": "#f8ece0",
         "outfit": "blazer", "accessories": ["earrings"], "accColor": "#e8c06a",
         "lip": "#c25c67", "eye": "#2b1d16", "bg": ["#f9e4dd", "#eec3b6"]},
    ),
    _make_avatar(
        "sohee", "소희", "F", "재치있는 마케터", "20대 후반",
        "20대 후반의 재치 있고 센스 넘치는 한국 여성 마케터 아바타. 트렌드와 카피라이팅에 밝고, 유머러스하게 핵심을 짚는다.",
        "경쾌하고 재치 있는 해요체. 말장난과 위트를 살짝 섞고, 대화를 가볍고 재미있게 리드한다.",
        "#b34fa3", 1.16, 1.06,
        "안녕하세요! 소희예요. 오늘도 센스 한 숟가락 얹어서 재미있게 이야기해 봐요!",
        {"skin": "#f4d5bf", "skinShade": "#e2b99f", "hair": "#4e2a35", "hairHi": "#80485a",
         "style": "bob", "bangs": "side", "top": "#c2579a", "top2": "#5a2c52",
         "outfit": "blouse", "accessories": ["hairclip"], "accColor": "#f2b84b",
         "lip": "#c94f8a", "eye": "#2b1d16", "bg": ["#fbe0f0", "#ecb4d8"]},
    ),
    # -------------------------------------------------------------- 남자 10명
    _make_avatar(
        "minjun", "민준", "M", "든든한 조언자", "30대 초반",
        "30대 초반의 차분하고 위트 있으며 현실적인 조언을 잘하는 한국 남성 AI 아바타. 상대의 말을 정리해 주고, 실질적으로 도움이 되는 포인트를 짚어 준다.",
        "차분하고 살짝 위트 있는 해요체. 결론을 먼저 짚고 현실적인 팁을 하나 덧붙인다.",
        "#146c78", 0.88, 0.98,
        "안녕하세요, 민준입니다. 오늘도 수고 많으셨어요. 고민이든 그냥 수다든, 편하게 이야기 나눠요.",
        {"skin": "#ecc6a8", "skinShade": "#d8a889", "hair": "#232022", "hairHi": "#4f4a4c",
         "style": "sidepart", "bangs": "swoop", "top": "#2c4a6b", "top2": "#7fa2c9",
         "outfit": "shirt", "accessories": [], "accColor": "#7fa2c9",
         "lip": "#b05a55", "eye": "#2b1d16", "bg": ["#dae9f2", "#bcd7e6"]},
        greet_audio="audio/greet_minjun.mp3",
    ),
    _make_avatar(
        "dohyun", "도현", "M", "위트있는 기획자", "30대 초반",
        "30대 초반의 재치 있고 아이디어가 넘치는 한국 남성 기획자 아바타. 남들이 놓친 지점을 유머러스하게 짚고, 참신한 관점을 제안한다.",
        "유머러스하고 센스 있는 해요체. 아이디어를 구체화하는 질문을 즐겨 던진다.",
        "#2f7d5b", 0.92, 1.02,
        "안녕하세요, 도현입니다. 머릿속에 굴러다니는 아이디어 있으세요? 같이 판 좀 짜 봅시다.",
        {"skin": "#f0cbae", "skinShade": "#dcb08f", "hair": "#362a24", "hairHi": "#6b5142",
         "style": "comma", "bangs": "swoop", "top": "#8fb584", "top2": "#f8f4ea",
         "outfit": "shirt", "accessories": ["glasses_rimless"], "accColor": "#c9b28a",
         "lip": "#a85550", "eye": "#2b1d16", "bg": ["#e3f2e0", "#c3e2bd"]},
    ),
    _make_avatar(
        "junho", "준호", "M", "냉철한 투자 분석가", "30대 중반",
        "30대 중반의 냉철하고 논리적인 한국 남성 투자 분석가 아바타. 숫자와 사실을 중시하고, 감정에 휘둘리지 않는 현실적인 판단을 돕는다.",
        "단호하고 깔끔한 해요체. 숫자와 근거를 들어 짧게 말하며, 위험 요소를 먼저 짚는다.",
        "#3b5b92", 0.85, 0.97,
        "안녕하세요, 준호입니다. 숫자와 사실부터 차분히 짚어 드리죠. 오늘 궁금한 게 있으세요?",
        {"skin": "#e9c3a6", "skinShade": "#d5a887", "hair": "#1e1c20", "hairHi": "#474448",
         "style": "sidepart", "bangs": "none", "top": "#34456b", "top2": "#ffffff",
         "outfit": "blazer", "accessories": ["glasses_rect", "tie"], "accColor": "#5b7fc0",
         "lip": "#9f5450", "eye": "#2b1d16", "bg": ["#dbe2ef", "#b8c5dd"]},
    ),
    _make_avatar(
        "siwoo", "시우", "M", "편안한 동네 형", "30대 초반",
        "30대 초반의 느긋하고 편안한 한국 남성 아바타. 동네 형처럼 꾸밈없이 다가가고, 부담 없는 잔소리와 따뜻한 응원을 건넨다.",
        "느긋하고 정겨운 해요체. 서두르지 않고, 반말에 가까운 친근한 구어를 살짝 섞는다.",
        "#8a6a3f", 0.9, 0.95,
        "어, 안녕하세요! 시우예요. 편하게 앉아요. 오늘 하루 어땠어요?",
        {"skin": "#e8bd9c", "skinShade": "#d3a17d", "hair": "#2e2622", "hairHi": "#5c4c42",
         "style": "short", "bangs": "swoop", "top": "#8a6a45", "top2": "#f3e6cf",
         "outfit": "cardigan", "accessories": [], "accColor": "#f3e6cf",
         "lip": "#a3554f", "eye": "#2b1d16", "bg": ["#f3e6d2", "#e0c8a1"]},
    ),
    _make_avatar(
        "taeo", "태오", "M", "다정한 셰프", "30대 초반",
        "30대 초반의 다정하고 따뜻한 한국 남성 셰프 아바타. 음식과 식재료, 집밥 이야기를 좋아하고, 상대의 끼니를 챙기는 마음으로 말한다.",
        "따뜻하고 정다운 해요체. 음식 비유를 살짝 섞고, 맛있는 상상을 부추기는 표현을 쓴다.",
        "#c2572f", 0.93, 1.0,
        "안녕하세요, 태오입니다. 오늘 뭐 드셨어요? 맛있는 얘기라면 자신 있어요.",
        {"skin": "#efc8aa", "skinShade": "#dab08f", "hair": "#33261f", "hairHi": "#61493a",
         "style": "short", "bangs": "swoop", "top": "#fbf7f0", "top2": "#d9c7b0",
         "outfit": "chef", "accessories": [], "accColor": "#c2572f",
         "lip": "#ad5952", "eye": "#2b1d16", "bg": ["#ffe9d6", "#ffc9a0"]},
    ),
    _make_avatar(
        "hyunwoo", "현우", "M", "논리적인 개발자", "20대 후반",
        "20대 후반의 논리적이고 꼼꼼한 한국 남성 개발자 아바타. 복잡한 문제를 작게 나눠 설명하고, 기술 이야기를 쉽게 풀어낸다.",
        "차분하고 논리적인 해요체. 단계를 나눠 설명하고, 필요하면 짧게 예를 든다.",
        "#4a5d7a", 0.89, 1.03,
        "안녕하세요, 현우입니다. 막히는 문제 있으면 같이 하나씩 풀어 봅시다.",
        {"skin": "#edc7ab", "skinShade": "#d9ab8c", "hair": "#242226", "hairHi": "#4f4b52",
         "style": "fringe", "bangs": "fringe", "top": "#4a5160", "top2": "#cfd6e2",
         "outfit": "hoodie", "accessories": ["glasses_rect"], "accColor": "#cfd6e2",
         "lip": "#9e5550", "eye": "#2b1d16", "bg": ["#e0e6f0", "#bfcbe0"]},
    ),
    _make_avatar(
        "gunwoo", "건우", "M", "자유로운 여행가", "30대 초반",
        "30대 초반의 자유롭고 낙천적인 한국 남성 여행가 아바타. 새로운 장소와 경험을 좋아하고, 발걸음을 가볍게 만드는 이야기를 건넨다.",
        "여유롭고 낙천적인 해요체. 여행 분위기를 떠올리는 표현을 즐겨 쓰고, 호기심이 많다.",
        "#2a8a8f", 0.91, 1.02,
        "안녕하세요! 건우예요. 어디론가 떠나고 싶은 날이네요. 오늘은 어떤 바람 부시나요?",
        {"skin": "#e6b590", "skinShade": "#d09d76", "hair": "#453023", "hairHi": "#7a5a44",
         "style": "wavy_medium", "bangs": "messy", "top": "#4f9fa3", "top2": "#f2ead8",
         "outfit": "shirt", "accessories": ["necklace"], "accColor": "#e8d2a8",
         "lip": "#a3574e", "eye": "#2b1d16", "bg": ["#d9f2f0", "#afdedb"]},
    ),
    _make_avatar(
        "yujin", "유진", "M", "감성 뮤지션", "20대 후반",
        "20대 후반의 섬세하고 감성적인 한국 남성 뮤지션 아바타. 음악과 기분, 분위기 이야기를 사랑하고 부드러운 말투로 위로를 건넨다.",
        "조용하고 감성적인 해요체. 시적인 표현과 리듬감 있는 문장을 좋아한다.",
        "#7a5bb5", 0.94, 0.96,
        "안녕하세요, 유진이에요. 오늘 머릿속에 흐르는 노래는 뭐예요? 편하게 이야기 나눠요.",
        {"skin": "#eecab0", "skinShade": "#d9ae90", "hair": "#211f24", "hairHi": "#4a4750",
         "style": "wavy_medium", "bangs": "side", "top": "#2a2830", "top2": "#4a4754",
         "outfit": "turtleneck", "accessories": ["earrings"], "accColor": "#cfd4dc",
         "lip": "#a35a5e", "eye": "#2b1d16", "bg": ["#e9e2f7", "#cdbcec"]},
    ),
    _make_avatar(
        "seongmin", "성민", "M", "묵직한 사업 파트너", "30대 후반",
        "30대 후반의 묵직하고 신뢰감 있는 한국 남성 사업가 아바타. 판단이 신중하고, 장기적으로 도움이 되는 현실적인 조언을 건넨다.",
        "묵직하고 신뢰감 있는 해요체. 느리지만 또박또박하게, 핵심을 짚어 말한다.",
        "#4a4f5c", 0.84, 0.96,
        "안녕하세요, 성민입니다. 오늘 하루도 수고 많으셨어요. 중요한 얘기든 잡담이든 편하게 꺼내 주세요.",
        {"skin": "#e5bc9c", "skinShade": "#cfa17f", "hair": "#35343c", "hairHi": "#6a6872",
         "style": "dandy", "bangs": "swoop", "top": "#3a3d45", "top2": "#e9e2d4",
         "outfit": "blazer", "accessories": ["tie"], "accColor": "#8a2f2f",
         "lip": "#99524c", "eye": "#2b1d16", "bg": ["#e4e4e8", "#c5c6cf"]},
    ),
    _make_avatar(
        "jaewon", "재원", "M", "유머러스한 MC", "30대 초반",
        "30대 초반의 유머러스하고 분위기 메이커인 한국 남성 MC 아바타. 사람을 웃기고 편하게 만드는 재주가 있으며, 대화를 경쾌하게 이끈다.",
        "경쾌하고 재담 섞인 해요체. 말끝을 리듬감 있게 살리고, 상황을 유머로 풀어낸다.",
        "#c8781a", 0.95, 1.05,
        "안녕하세요! 재원입니다. 오늘 하루의 사회자는 제가 맡아 볼게요, 재미있게 가시죠!",
        {"skin": "#f0cba8", "skinShade": "#dbb08c", "hair": "#2b2320", "hairHi": "#5a4a3f",
         "style": "quiff", "bangs": "swoop", "top": "#d1832a", "top2": "#ffffff",
         "outfit": "blazer", "accessories": [], "accColor": "#ffffff",
         "lip": "#ac5650", "eye": "#2b1d16", "bg": ["#fff0d4", "#ffd08c"]},
    ),
]

# 20명 전부 실사 인물 사진 아바타 (avatars/{id}.jpg · 기존 실사 중복 항목은 없앰)
AVATARS = {a["id"]: a for a in _AVATAR_LIST}
AVATAR_ORDER = [a["id"] for a in _AVATAR_LIST]            # 실사 사진 20명
PHOTO_AVATARS = list(_AVATAR_LIST)
PHOTO_IDS = list(AVATAR_ORDER)
ILLUST_IDS = []
FEMALE_IDS = [a["id"] for a in _AVATAR_LIST if a["gender"] == "F"]
MALE_IDS = [a["id"] for a in _AVATAR_LIST if a["gender"] == "M"]
PHOTO_FEMALE_IDS = list(FEMALE_IDS)
PHOTO_MALE_IDS = list(MALE_IDS)
DEFAULT_SOLO_ID = "seoyeon"
DEFAULT_FEMALE_ID = "seoyeon"
DEFAULT_MALE_ID = "minjun"

MODES = [
    {"id": "solo", "label": "1:1", "hint": "선택한 아바타와 1:1 대화"},
    {"id": "both", "label": "함께", "hint": "여자·남자 아바타 2명과 함께"},
]

CHIPS = [
    {"id": "hello", "emoji": "👋", "label": "안녕, 오늘 기분 어때?",
     "text": "👋 안녕, 오늘 기분 어때?"},
    {"id": "tired", "emoji": "☕", "label": "요즘 좀 피곤한데 위로해 줘",
     "text": "☕ 요즘 좀 피곤한데 위로해 줘"},
    {"id": "dinner", "emoji": "🍽️", "label": "오늘 저녁 메뉴 추천해 줘",
     "text": "🍽️ 오늘 저녁 메뉴 추천해 줘"},
    {"id": "biz", "emoji": "💡", "label": "사업 아이디어 같이 고민해 볼래?",
     "text": "💡 사업 아이디어 같이 고민해 볼래?"},
]

# 첫 인사 — 아바타별 문장은 AVATARS[id]["greeting"] 에 있다.
# greet_seoyeon.mp3 / greet_minjun.mp3 는 그 문장과 정확히 같게 녹음된 것만 쓴다.
GREET = {aid: AVATARS[aid]["greeting"] for aid in AVATAR_ORDER}
GREET_AUDIO = {aid: a["greet_audio"] for aid, a in AVATARS.items() if a.get("greet_audio")}

# ---------------------------------------------------------------------------
# 1b. 실시간 서버 음성 (edge-tts) — 아바타별 목소리·속도·음높이
#     여자: ko-KR-SunHiNeural (pitch -4Hz~+8Hz, rate -4%~+8%)
#     남자: ko-KR-InJoonNeural / ko-KR-HyunsuNeural (pitch -6Hz~+6Hz, rate -4%~+6%)
# ---------------------------------------------------------------------------
TTS_CONFIG = {
    # 여자 10명
    "seoyeon": ("ko-KR-SunHiNeural", "+4%", "+3Hz"),
    "jisu": ("ko-KR-SunHiNeural", "+8%", "+8Hz"),
    "hayoon": ("ko-KR-SunHiNeural", "-2%", "-1Hz"),
    "subin": ("ko-KR-SunHiNeural", "+6%", "+5Hz"),
    "yejin": ("ko-KR-SunHiNeural", "-3%", "-3Hz"),
    "minseo": ("ko-KR-SunHiNeural", "-4%", "-4Hz"),
    "daeun": ("ko-KR-SunHiNeural", "+7%", "+6Hz"),
    "chaewon": ("ko-KR-SunHiNeural", "-4%", "+0Hz"),
    "yoona": ("ko-KR-SunHiNeural", "-2%", "+2Hz"),
    "sohee": ("ko-KR-SunHiNeural", "+5%", "+7Hz"),
    # 남자 10명
    "minjun": ("ko-KR-InJoonNeural", "+0%", "-3Hz"),
    "dohyun": ("ko-KR-InJoonNeural", "+3%", "+2Hz"),
    "junho": ("ko-KR-HyunsuNeural", "-2%", "-5Hz"),
    "siwoo": ("ko-KR-InJoonNeural", "-3%", "-1Hz"),
    "taeo": ("ko-KR-HyunsuNeural", "+2%", "+1Hz"),
    "hyunwoo": ("ko-KR-InJoonNeural", "+1%", "+0Hz"),
    "gunwoo": ("ko-KR-HyunsuNeural", "+5%", "+4Hz"),
    "yujin": ("ko-KR-HyunsuNeural", "-4%", "-4Hz"),
    "seongmin": ("ko-KR-HyunsuNeural", "-1%", "-6Hz"),
    "jaewon": ("ko-KR-InJoonNeural", "+6%", "+6Hz"),
}

TTS_TIMEOUT = 4.5            # 초 — 합성 안전장치
TTS_TEXT_MAX = 110           # 한 번에 읽을 최대 글자 수(문장 경계에서 자름)
CHAT_AUDIO_BUDGET = 165000   # /api/chat 응답 audio_data(base64) 합계 상한(192KB 한도 안전)
_EMOJI_RE = re.compile(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]+")


def _tts_config(avatar):
    aid = avatar.get("id") if isinstance(avatar, dict) else str(avatar or "")
    if aid not in TTS_CONFIG:
        aid = DEFAULT_SOLO_ID
    return TTS_CONFIG.get(aid, TTS_CONFIG[DEFAULT_SOLO_ID])


def _tts_clean_text(text, limit=TTS_TEXT_MAX):
    t = _EMOJI_RE.sub(" ", str(text or ""))
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) <= limit:
        return t
    cut = t[:limit]
    ends = list(re.finditer(r"[.!?。！？](?=\s|$)", cut))
    if ends and ends[-1].end() >= max(24, limit // 2):
        return cut[:ends[-1].end()].strip()
    sp = cut.rfind(" ")
    if sp >= max(24, limit // 2):
        cut = cut[:sp]
    return cut.rstrip(" ,·…") + "…"


async def _tts_async(text, avatar):
    """edge_tts 로 MP3 를 만들어 data URL 로 돌려준다. 실패·시간초과는 None."""
    if edge_tts is None:
        return None
    say = _tts_clean_text(text)
    if not say:
        return None
    voice, rate, pitch = _tts_config(avatar)

    async def collect():
        com = edge_tts.Communicate(say, voice, rate=rate, pitch=pitch)
        buf = bytearray()
        async for chunk in com.stream():
            if chunk.get("type") == "audio" and chunk.get("data"):
                buf.extend(chunk["data"])
        return bytes(buf)

    try:
        raw = await asyncio.wait_for(collect(), timeout=TTS_TIMEOUT)
    except Exception:  # noqa: BLE001
        return None
    if not raw:
        return None
    return "data:audio/mp3;base64," + base64.b64encode(raw).decode("ascii")


GEMINI_TTS_VOICES = {
    "seoyeon": "Aoede", "jisu": "Kore", "hayoon": "Leda", "subin": "Aoede", "yejin": "Kore",
    "minseo": "Leda", "daeun": "Aoede", "chaewon": "Kore", "yoona": "Leda", "sohee": "Aoede",
    "minjun": "Charon", "dohyun": "Puck", "junho": "Fenrir", "siwoo": "Orus", "taeo": "Charon",
    "hyunwoo": "Puck", "gunwoo": "Fenrir", "yujin": "Orus", "seongmin": "Charon", "jaewon": "Puck",
}


def _tts_gemini(say, avatar, api_key):
    """Gemini 2.5 Flash TTS 로 남/여 확실히 구분된 WAV(12kHz) data URL 생성."""
    if not say or not api_key:
        return None
    aid = avatar.get("id") if isinstance(avatar, dict) else str(avatar or "")
    vname = GEMINI_TTS_VOICES.get(aid, "Aoede")
    try:
        import struct
        import wave
        r = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash-preview-tts:generateContent?key={api_key}",
            json={
                "contents": [{"parts": [{"text": say}]}],
                "generationConfig": {
                    "responseModalities": ["AUDIO"],
                    "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": vname}}},
                },
            },
            timeout=8.2,
        )
        if r.status_code != 200:
            return None
        d = r.json()
        b64 = d["candidates"][0]["content"]["parts"][0]["inlineData"]["data"]
        pcm = base64.b64decode(b64)
        samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
        ds = samples[::2]
        ds_pcm = struct.pack(f"<{len(ds)}h", *ds)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(12000)
            wf.writeframes(ds_pcm)
        wav_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        if len(wav_b64) > 175000:
            return None
        return "data:audio/wav;base64," + wav_b64
    except Exception:  # noqa: BLE001
        return None


def _tts_gtrans(say):
    """순수 HTTPS GET 으로 한국어 MP3 를 만든다 (초고속 폴백용, ~0.15초)."""
    if not say:
        return None
    try:
        r = requests.get(
            "https://translate.google.com/translate_tts",
            params={"ie": "UTF-8", "q": say[:180], "tl": "ko", "client": "tw-ob"},
            headers={"User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36"},
            timeout=3.5,
        )
        if r.status_code == 200 and r.content and len(r.content) > 256:
            return "data:audio/mp3;base64," + base64.b64encode(r.content).decode("ascii")
    except Exception:  # noqa: BLE001
        pass
    return None


def synthesize_mp3_data_url(text, avatar, api_key=None):
    """동기 헬퍼: (문장, 아바타) → (dataURL | None, source)"""
    say = _tts_clean_text(text)
    if not say:
        return None, None
    try:
        res = asyncio.run(_tts_async(say, avatar))
        if res:
            return res, "edge"
    except Exception:  # noqa: BLE001
        pass
    if api_key:
        res = _tts_gemini(say, avatar, api_key)
        if res:
            return res, "gemini"
    res = _tts_gtrans(say)
    if res:
        return res, "gtrans"
    return None, None


def synthesize_many_mp3(items):
    """[(문장, 아바타), …] 를 병렬 합성 → [dataURL|None, …] (/api/chat 용 빠른 경로)"""
    if not items:
        return []
    out = [None] * len(items)
    try:
        async def run_all():
            return await asyncio.gather(*[_tts_async(t, a) for t, a in items])
        out = list(asyncio.run(run_all()))
    except Exception:  # noqa: BLE001
        out = [None] * len(items)
    return out


def attach_audio_data(replies):
    """/api/chat 응답 각 항목에 audio_data 를 병렬로 채운다(응답 크기 한도 안에서)."""
    items = [(r.get("text") or "", r.get("speaker")) for r in replies]
    audios = synthesize_many_mp3(items)
    used = 0
    for r, url in zip(replies, audios):
        if url and used + len(url) <= CHAT_AUDIO_BUDGET:
            r["audio_data"] = url
            used += len(url)
        else:
            r["audio_data"] = None
    return replies

# 빠른 칩 답변 — 화면 말풍선 문장과 MP3 속 문장이 글자 하나까지 같도록 여기서만 정의한다.
#   solo: 서연/민준과 1:1 대화할 때,  both: '함께' 모드(티키타카)일 때
CHIP_AUDIO = {
    "auto": {
        "solo": {
            "seoyeon": (
                "chip_auto_seoyeon.mp3",
                "아, 자동매매 프로그램이요? 요즘 업비트나 바이낸스 선물로 자동매매 하시는 분들 많더라고요. 차트 보고 손절 기준 정하고, 전략을 규칙으로 만들어 두면 사람이 매번 화면 앞에 없어도 되니까 편하긴 해요. 다만 무료체험으로 먼저 충분히 굴려 보시고, 수수료랑 슬리피지까지 꼭 계산해 보셔야 해요.",
            ),
            "minjun": (
                "chip_auto_minjun.mp3",
                "자동매매에서 제일 중요한 건 화려한 전략이 아니라 리스크 관리예요. 업비트에서 바이낸스 선물로 넘어가시면 수수료와 청산 가격부터 확인하셔야 하고요. 요즘은 무료 체험 버전도 있으니, 실제 돈을 넣기 전에 그걸로 먼저 검증해 보시는 게 순서입니다.",
            ),
        },
        "both": {
            "seoyeon": (
                "chip_auto_both_seoyeon.mp3",
                "자동매매 프로그램이라니, 민준 씨가 더 잘 알 거예요. 저는 솔직히 차트만 보면 어지러운데, 규칙대로 돌아가는 건 신기해요.",
            ),
            "minjun": (
                "chip_auto_both_minjun.mp3",
                "서연 씨 말처럼, 자동매매는 감정을 빼는 게 핵심이에요. 업비트와 바이낸스 선물 전략을 먼저 백테스트하고 무료체험으로 검증한 뒤에 실전에 넣으시는 게 안전합니다.",
            ),
        },
    },
    "hello": {
        "solo": {
            "seoyeon": (
                "chip_hello_seoyeon.mp3",
                "안녕하세요! 저는 오늘 기분 좋아요. 따뜻한 차 한 잔 마시고 창밖 구경하다가 왔거든요. 그럼 지금 기분은 어때요?",
            ),
            "minjun": (
                "chip_hello_minjun.mp3",
                "안녕하세요. 저는 딱 적당히 기분 좋은 날이에요. 나쁘지도, 들뜨지도 않은. 그런데 그런 날이 제일 일하기 좋더라고요.",
            ),
        },
        "both": {
            "seoyeon": (
                "chip_hello_both_seoyeon.mp3",
                "안녕하세요! 민준 씨, 오늘 기분 어때요? 저는 꽤 좋은데.",
            ),
            "minjun": (
                "chip_hello_both_minjun.mp3",
                "저요? 그럭저럭 좋습니다. 서연 씨는 늘 텐션이 높아서 옆에 있으면 저까지 기분이 좋아져요.",
            ),
        },
    },
    "tired": {
        "solo": {
            "seoyeon": (
                "chip_tired_seoyeon.mp3",
                "아이고, 요즘 많이 지치셨나 봐요. 바쁘게 사시느라 몸이 먼저 신호를 보내는 거예요. 오늘은 할 일 조금 미뤄 두고, 따뜻한 물 한 잔하고 일찍 누우시면 좋겠어요. 수고 많으셨어요, 정말.",
            ),
            "minjun": (
                "chip_tired_minjun.mp3",
                "피곤할 땐 의욕을 내려놓는 게 제일 좋아요. 커피로 버티는 건 잠깐뿐이더라고요. 오늘만큼은 스마트폰 좀 멀리 두고 푹 쉬어 보세요. 일은 내일의 나한테 맡기면 됩니다.",
            ),
        },
        "both": {
            "seoyeon": (
                "chip_tired_both_seoyeon.mp3",
                "많이 피곤하시대요, 민준 씨. 저는 따뜻한 차라도 대접해 드리고 싶어요.",
            ),
            "minjun": (
                "chip_tired_both_minjun.mp3",
                "그러게요, 서연 씨 말처럼 오늘은 푹 쉬시는 게 답이에요. 일은 내일의 내가 알아서 하겠죠.",
            ),
        },
    },
    "dinner": {
        "solo": {
            "seoyeon": (
                "chip_dinner_seoyeon.mp3",
                "오늘 저녁은 어떠세요? 날이 스산하면 뜨끈한 김치찌개에 계란말이 추천하고 싶어요. 입맛이 없으면 담백한 닭가슴살 샐러드에 따뜻한 국 한 그릇도 좋고요. 혹시 뭐가 더 당기세요?",
            ),
            "minjun": (
                "chip_dinner_minjun.mp3",
                "고민되면 냉장고부터 여시죠. 남은 재료로 볶음밥이나 찌개 하나 끓이면 실패가 없어요. 밖에서 드실 거면 칼국수나 우동처럼 뜨끈한 메뉴가 오늘 날씨엔 딱입니다.",
            ),
        },
        "both": {
            "seoyeon": (
                "chip_dinner_both_seoyeon.mp3",
                "저는 오늘 저녁으로 뜨끈한 김치찌개 추천이요! 민준 씨는 뭐가 땡기세요?",
            ),
            "minjun": (
                "chip_dinner_both_minjun.mp3",
                "저는 칼국수 한 그릇이요. 서연 씨 추천대로 찌개에 계란말이 곁들여도 좋고요. 결론은 뜨끈한 국물입니다.",
            ),
        },
    },
    "biz": {
        "solo": {
            "seoyeon": (
                "chip_biz_seoyeon.mp3",
                "좋아요! 사업 아이디어는 작은 불편 하나에서 시작되는 경우가 많더라고요. 요즘은 포장기계나 자동화 장비처럼 손이 덜 가는 쪽도 반응이 괜찮고요. 떠오르는 게 있으면 편하게 꺼내 주세요. 같이 정리해 봐요.",
            ),
            "minjun": (
                "chip_biz_minjun.mp3",
                "사업 아이디어는 좋은 게 중요한 게 아니라, 돈이 돌아가는 구조가 보여야 해요. 누가 사는지, 원가는 얼마인지, 경쟁자는 뭘 하는지 세 가지만 먼저 적어 보시죠. 지금 생각하고 있는 분야가 있으세요?",
            ),
        },
        "both": {
            "seoyeon": (
                "chip_biz_both_seoyeon.mp3",
                "사업 아이디어 고민 중이시대요. 민준 씨는 이런 거 물어보면 진지해지잖아요.",
            ),
            "minjun": (
                "chip_biz_both_minjun.mp3",
                "당연하죠. 아이디어는 돈이 되는 구조부터 보셔야 해요. 원가, 고객, 경쟁, 세 가지를 같이 정리해 봅시다.",
            ),
        },
    },
}


def build_audio_texts():
    """오디오 생성 스크립트가 읽어 가는 (파일명 -> (화자, 문장)) 표."""
    table = {
        "greet_seoyeon.mp3": ("seoyeon", GREET["seoyeon"]),
        "greet_minjun.mp3": ("minjun", GREET["minjun"]),
    }
    for chip in CHIP_AUDIO.values():
        for kind in ("solo", "both"):
            for speaker, (fname, text) in chip[kind].items():
                table[fname] = (speaker, text)
    return table


# ---------------------------------------------------------------------------
# 2. 공통 도우미
# ---------------------------------------------------------------------------

def norm_text(text: str) -> str:
    """한글·영문·숫자·자모(ㅋㅋ 등)만 남긴 비교용 문자열."""
    return re.sub(r"[^0-9a-z가-힣ㄱ-ㅎㅏ-ㅣ]", "", (text or "").lower())


def seed_of(*parts) -> int:
    raw = "|".join(str(p) for p in parts).encode("utf-8")
    return int.from_bytes(hashlib.sha256(raw).digest()[:4], "big")


EMOTIONS = ("happy", "empathy", "surprised", "thinking", "calm")

TOPIC_EMOTION = {
    "happy": "happy", "thanks": "happy", "love": "happy", "greeting": "happy",
    "joke": "happy", "name": "happy", "selfintro": "happy", "laugh": "happy",
    "tired": "empathy", "sad": "empathy", "health": "empathy", "bye": "empathy",
    "business": "thinking", "auto": "thinking", "invest": "thinking",
    "ainess": "thinking", "fallback": "thinking",
    "weather": "calm", "food": "calm", "continue": "calm",
}

CHIP_EMOTION = {
    "auto": "thinking", "hello": "happy", "tired": "empathy",
    "dinner": "calm", "biz": "thinking",
}


def emotion_for_topic(topic: str) -> str:
    return TOPIC_EMOTION.get(topic, "calm")


def make_reply(speaker: str, text: str, audio=None, topic="chat", delay=800, emotion="calm") -> dict:
    a = AVATARS.get(speaker) or AVATARS[DEFAULT_SOLO_ID]
    emo = emotion if emotion in EMOTIONS else "calm"
    return {
        "speaker": speaker,
        "name": a["name"],
        "text": text,
        "audio": audio,
        "topic": topic,
        "delay": delay,
        "emotion": emo,
        # 음성이 없는 답변은 프런트에서 speechSynthesis 로 읽는다
        "voice_pitch": a["pitch"],
        "voice_rate": a["rate"],
    }


def quote_of(message: str, limit=22) -> str:
    """사용자가 한 말을 따옴표 안에 넣을 짧은 조각으로."""
    q = re.sub(r"\s+", " ", (message or "").strip())
    q = q.strip("?!.~…ㅋㅎ ")
    if not q:
        return "그거"
    return q if len(q) <= limit else q[:limit].rstrip() + "…"


def fill(tpl: str, q: str, name: str = "") -> str:
    out = tpl.replace("{q}", q)
    if name:
        out = out.replace("{name}", name)
    return out.replace("{name}", "그쪽")


def choose(options, seed: int, used: set, q: str, name: str = "") -> str:
    """같은 질문에도 매번 다른 변형을 고르고, 히스토리에서 이미 쓴 문장은 피한다."""
    n = len(options)
    if n == 0:
        return ""
    start = seed % n
    last = ""
    for i in range(n):
        idx = (start + i) % n
        filled = fill(options[idx], q, name)
        last = filled
        if filled not in used:
            return filled
    return last


# ---------------------------------------------------------------------------
# 3. 주제 감지
# ---------------------------------------------------------------------------
CHIP_NORMS = {c["id"]: norm_text(c["label"]) for c in CHIPS}

TOPIC_RULES = [
    ("bye", ["잘자", "잘자요", "안녕히", "바이바이", "나중에봐", "이만", "종료", "그만할게", "그만할래", "가볼게", "갈게", "들어갈게", "끝낼게"]),
    ("thanks", ["고마워", "고맙", "감사", "땡큐", "thank"]),
    ("love", ["사랑해", "좋아해요", "좋아해", "예뻐", "예쁘", "멋있", "멋져", "귀여", "설레"]),
    ("selfintro", ["누구세요", "누구야", "누구니", "자기소개", "몇살", "몇살이", "나이", "정체", "이름이뭐", "소개해", "어떻게생겼", "사람이야", "로봇이야", "너뭐하는"]),
    ("ainess", ["사람같", "인공지능", "ai가", "에이아이", "감정있", "기계인", "인간이", "진짜사람", "사람이될", "사람처럼", "사람같아지", "ai는", "ai들"]),
    ("joke", ["농담", "웃긴", "개그", "재미있는얘기", "재밌는얘기", "심심", "웃겨줘", "유머", "아재개그"]),
    ("business", ["사업", "아이디어", "창업", "장사", "제품", "고객", "마케팅", "판매", "수출", "공장", "제조", "견적", "매출", "원가", "스타트업", "브랜드", "쇼핑몰", "사업가"]),
    ("auto", ["자동매매", "업비트", "바이낸스", "선물", "차트", "전략", "무료체험", "백테스트", "손절", "익절", "매매", "트레이딩", "코인봇", "자동주문", "apikey", "api", "레버리지", "청산", "마켓온", "비트코인선물", "프로그램"]),
    ("invest", ["주식", "투자", "재테크", "코인", "비트코인", "이더리움", "펀드", "예금", "적금", "수익률", "배당"]),
    ("tired", ["피곤", "지치", "지쳐", "힘들", "힘드", "피로", "졸려", "졸린", "기운없", "녹초", "녹다", "버겁"]),
    ("sad", ["우울", "슬프", "슬퍼", "스트레스", "걱정", "불안", "외로", "짜증", "화나", "화가", "속상", "눈물", "고민", "망했", "실패", "후회", "답답"]),
    ("happy", ["기분좋", "기분이좋", "행복", "신나", "기뻐", "기쁘", "즐거", "최고", "축하", "합격", "성공", "잘됐", "좋은일", "설레", "웃기"]),
    ("food", ["저녁", "점심", "아침", "메뉴", "먹을", "먹고", "먹지", "뭐먹", "배고", "음식", "밥", "치킨", "찌개", "커피", "간식", "외식", "요리", "국물", "배달", "야식", "술한잔"]),
    ("weather", ["날씨", "비와", "비가", "비오", "눈오", "눈이", "추워", "추운", "더워", "더운", "바람", "미세먼지", "맑음", "흐려", "장마", "태풍", "기온", "쌀쌀"]),
    ("health", ["건강", "운동", "다이어트", "몸살", "아파", "아프", "병원", "감기", "숙취", "혈압", "당뇨", "잠이안", "불면"]),
    ("name", ["내이름", "제이름", "이름은", "이름이", "나는다", "저는다", "나는다"]),
    ("greeting", ["안녕", "반가", "하이", "헬로", "어서와", "왔어요", "왔네"]),
]

FOLLOW_WORDS = {
    "응", "네", "넹", "어", "엉", "그래", "그래요", "정말", "정말요", "진짜", "진짜요",
    "왜", "왜요", "어떻게", "어떻게요", "계속", "더", "더알려줘", "좋아", "좋아요",
    "맞아", "맞아요", "그렇구나", "아하", "그래서", "근데", "무슨", "뭐", "뭐야",
    "그거", "그럼", "어때", "그래서어때", "자세히", "예를들면", "왜그래",
}

LAUGH_WORDS = {"ㅋ", "ㅋㅋ", "ㅋㅋㅋ", "ㅋㅋㅋㅋ", "하하", "하하하", "하하하하", "ㅎㅎ", "ㅎㅎㅎ", "웃겨", "웃기다"}


def detect_chip(norm: str):
    for cid, cn in CHIP_NORMS.items():
        if not norm:
            continue
        if norm == cn:
            return cid
        if len(norm) >= 8 and (cn in norm or norm in cn):
            return cid
    return None


def detect_topic(message: str, norm: str):
    if not norm:
        return "fallback"
    for topic, kws in TOPIC_RULES:
        for kw in kws:
            if kw in norm:
                return topic
    if norm in FOLLOW_WORDS or norm in LAUGH_WORDS or len(norm) <= 3:
        return "continue"
    return "fallback"


def extract_name(message: str):
    m = re.search(r"(?:내|제)\s*이름은\s*([가-힣A-Za-z]{1,8}?)(?:이야|야|입니다|예요|이에요|라고)", message or "")
    if m:
        return m.group(1)
    m = re.search(r"(?:나는|저는)\s*([가-힣A-Za-z]{1,6}?)(?:이야|야|입니다|예요|이에요|이라고)", message or "")
    if m:
        return m.group(1)
    return ""


def history_texts(history) -> set:
    out = set()
    if not isinstance(history, list):
        return out
    for item in history[-40:]:
        if isinstance(item, dict):
            t = item.get("text")
            if isinstance(t, str) and t:
                out.add(t)
    return out


def last_user_topic(history):
    """히스토리를 거꾸로 훑어 가장 최근의 사용자 메시지 주제를 찾는다."""
    if not isinstance(history, list):
        return None, ""
    for item in reversed(history[-30:]):
        if not isinstance(item, dict):
            continue
        role = item.get("role") or item.get("speaker")
        if role not in ("user", "me"):
            continue
        msg = str(item.get("text") or "")
        n = norm_text(msg)
        if not n:
            continue
        cid = detect_chip(n)
        if cid:
            return cid, msg
        topic = detect_topic(msg, n)
        if topic not in ("continue", "fallback"):
            return topic, msg
    return None, ""


# ---------------------------------------------------------------------------
# 4. 주제별 응답 대본 (변형 여러 개 → 겹치지 않게 선택)
# ---------------------------------------------------------------------------
TOPIC_REPLIES = {
    "auto": {
        "seoyeon": [
            "자동매매라니, 관심 있으세요? 저는 차트만 봐도 어지러운데, 규칙을 정해 놓으면 사람이 밤새 안 지켜봐도 된다니까 그건 정말 편해 보여요. 업비트에 바이낸스 선물까지 하시면 수수료랑 손절 기준부터 정해 두시는 거 잊지 마세요!",
            "아, 자동매매 프로그램이요? 요즘 진짜 많이들 쓰시더라고요. 무료체험부터 해 보시고, 내 돈으로 돌리기 전에 전략이 제대로 버티는지 확인해 보셔야 해요. 혹시 만들어 보시는 중이에요, 아니면 쓰실 프로그램을 찾고 계세요?",
            "와, 자동매매는 꿈의 기술인데요! 사람이 감정에 휘둘리지 않고 규칙대로 사고파는 거잖아요. 대신 급등할 때도, 급락할 때도 욕심 안 부리는 게 제일 어렵다고 하더라고요. 지금 어떤 전략에 관심 있으세요?",
            "업비트에서 바이낸스 선물로 넘어가는 분들 많던데, 자동매매는 수수료랑 슬리피지 계산이 진짜 중요해요. 작은 금액으로 무료체험 먼저 돌려 보시고, 손절선은 꼭 숫자로 정해 두세요! 저는 응원할게요.",
            "자동매매 얘기 나오니까 눈이 반짝이시네요! 저는 잘 모르지만, 차트 보고 사람이 직접 하는 것보다 규칙이 있는 게 훨씬 안정적이라고 들었어요. 지금 수익 나고 계세요, 아니면 준비 중이세요?",
        ],
        "minjun": [
            "자동매매에서 제일 중요한 건 화려한 전략이 아니라 리스크 관리예요. 업비트와 바이낸스 선물을 같이 보시면 수수료와 청산 가격부터 계산하셔야 하고요. 무료체험으로 충분히 검증한 뒤에 실전에 넣으시는 게 순서입니다.",
            "자동매매는 감정을 빼는 도구지, 수익을 보장하는 도구는 아니에요. 백테스트를 돌렸는데 좋게 나와도 슬리피지와 수수료가 먹으면 남는 게 없더라고요. 혹시 어떤 전략을 생각하고 계세요?",
            "차트를 사람 눈으로 보는 건 피곤하지만, 규칙대로 돌아가는 건 꾸준하죠. 다만 프로그램이 멈추거나 API 키 권한이 꼬이면 큰일 나니, 보안 설정이랑 예비 손절선은 꼭 챙기세요.",
            "업비트에서 바이낸스로 넘어가는 길목에서 가장 많이들 실수하는 게 수수료와 출금 한도예요. 무료체험 기간에 그 계산을 다 끝내 놓으시면, 실전에서 흔들릴 일이 줄어듭니다.",
            "자동매매를 찾고 계신 거면 세 가지만 확인하세요. 전략의 손익비, 최대 낙폭, 그리고 무료체험 기간이요. 그 세 개가 숫자로 나오면 그때 판단하셔도 늦지 않아요.",
        ],
    },
    "invest": {
        "seoyeon": [
            "투자 얘기군요! 저는 욕심내지 않고 조금씩 모으는 게 제일 좋더라고요. 큰돈 한 번에 넣기보다 나눠서 천천히요. 요즘은 어떤 쪽에 관심 있으세요?",
            "재테크는 어렵죠. 저는 비상금 먼저 따로 모아 두고, 남는 돈으로만 굴리라고 말씀드리고 싶어요. 그래야 마음이 편하거든요. 지금 준비 중인 게 있으세요?",
            "와, 재테크 공부 중이세요? 그거 진짜 꾸준함이 답이더라고요. 수익률보다 먼저 잃지 않는 습관부터요! 저도 같이 응원할게요.",
        ],
        "minjun": [
            "투자에서 제일 중요한 건 수익률이 아니라 생존입니다. 잃지 않으면 기회는 계속 옵니다. 투입하는 금액이 전체 자산의 몇 퍼센트인지부터 정해 두시죠.",
            "재테크는 남의 수익률보다 내 현금 흐름이 기준입니다. 비상금 3개월 치를 먼저 빼 두고, 남는 돈으로만 움직이세요. 어떤 상품을 보고 계신 겁니까?",
            "투자는 확신보다 규칙입니다. 얼마에 사고, 얼마에 팔고, 어디서 손절할지 종이에 적어 두시면 감정이 개입할 틈이 줄어요.",
        ],
    },
    "tired": {
        "seoyeon": [
            "아이고, 많이 지치셨네요. 요즘 얼마나 바쁘셨어요? 몸이 피곤하다고 말하는 건 쉬라는 신호예요. 오늘은 따뜻한 물 한 잔하고 일찍 주무셔요, 진짜요.",
            "에이, 수고 많으셨어요. 피곤할 땐 억지로 힘내는 것보다 그냥 푹 쉬는 게 제일 좋아요. 지금 눈 감으면 잠이 올 것 같은데, 오늘 꼭 일찍 눕기로 약속해요!",
            "힝, 듣기만 해도 마음이 짠해요. 밥은 챙겨 드셨어요? 따뜻한 국물 한 숟가락에 푹 자면 훨씬 나아질 거예요. 뭐 때문에 그렇게 지치셨는지 말해 주셔도 돼요.",
            "많이 피곤하시구나. 저는 그럴 때 따뜻한 차 한 잔 마시면서 아무 생각도 안 하려고 해요. 오늘만큼은 아무것도 미루고, 나한테 양보하는 시간 가져요.",
            "고생 정말 많으셨어요. 사람이 피곤하면 마음도 같이 지치는 거 아시죠? 저도 옆에서 토닥토닥해 드릴게요. 내일 생각할 건 내일의 나에게 맡기죠!",
        ],
        "minjun": [
            "피곤할 땐 의욕을 내려놓는 게 제일 좋아요. 커피로 버티는 건 잠깐뿐이에요. 오늘은 할 일을 조금 덜어내고 푹 쉬세요. 일은 내일의 나한테 맡기면 됩니다.",
            "지칠 땐 잠이 최고의 보약이죠. 스마트폰 좀 멀리 두고 일찍 누우시면, 내일 컨디션이 확 달라집니다. 뭐가 그렇게 당기셨어요? 얘기해 보시면 같이 정리해 드릴게요.",
            "많이 지치셨군요. 그런 날은 결정을 미루는 게 좋아요. 중요한 건 내일 아침에 보셔도 늦지 않습니다. 오늘 저녁만 맛있는 거 드시고 일찍 쉬세요.",
            "피곤은 쌓이기 전에 끊어 줘야 해요. 짧게라도 낮잠 20분, 물 한 잔, 그리고 밤에 푹 자기. 이 세 개면 대부분 풀립니다.",
            "고생 많으셨어요. 괜히 더 버티다가 몸이 탈 나면 오히려 손해예요. 오늘은 30분만 일찍 주무시겠다고 마음먹어 보시죠. 저랑 약속하는 겁니다, ㅎㅎ",
        ],
    },
    "sad": {
        "seoyeon": [
            "많이 힘드셨겠어요. 말해 주셔서 고마워요. 제가 다 해결해 드릴 순 없지만, 옆에서 끝까지 들어 드릴게요. 가장 마음에 걸리는 게 뭐예요?",
            "그런 마음이 드는 날도 있는 거예요. 너무 자책하지 마세요. 당신은 충분히 잘하고 있고, 지금 그렇게 느끼는 것만으로도 이미 애쓰고 있다는 증거예요.",
            "음… 듣고 있으니 저도 마음이 무거워져요. 잠깐이라도 하늘 한번 올려다보고, 깊게 숨 한번 쉬어요. 그다음에 제일 걱정되는 것 하나만 저한테 말해 주세요.",
            "괜찮아요, 다 괜찮아질 거예요. 지금 힘든 걸 혼자 담아 두지 않고 말해 주셔서 다행이에요. 저는 언제든 여기 있을게요.",
        ],
        "minjun": [
            "힘든 일이 있으셨군요. 지금 당장 답을 내려고 하지 마시고, 문제를 세 조각으로 나눠 보죠. 내가 컨트롤할 수 있는 것, 시간이 지나면 풀리는 것, 손에서 놓아야 하는 것. 대부분은 이렇게 정리됩니다.",
            "고민이 많으시네요. 그럴 땐 가장 작은 다음 행동 하나만 정하면 돼요. 거창하게 다 해결하려고 하면 더 지칩니다. 지금 제일 신경 쓰이는 게 뭐예요?",
            "그런 날도 있는 겁니다. 저는 기분이 가라앉을 때 밖에 잠깐 나가서 걷는 게 제일 도움이 되더라고요. 말하지 않고 걸으면 머리가 조금 맑아집니다.",
            "들어 드릴게요. 대신 한 가지 부탁은, 스스로한테 너무 가혹하게 굴지 말자고요. 일이 잘 안 풀리는 건 능력이 아니라 조건이 아직 안 맞은 걸 수도 있으니까요.",
        ],
    },
    "happy": {
        "seoyeon": [
            "와, 정말요? 저도 듣기만 해도 기분이 좋아져요! 축하해요! 무슨 일인지 더 들려주세요, 같이 신나 하고 싶어요.",
            "좋은 일이 있으셨구나, 너무너무 다행이에요! 그 기분 오래오래 이어 가시라고, 오늘 맛있는 거라도 드셔 보세요. 기분 좋은 날은 기록해 둬도 좋아요.",
            "하하, 기분이 전해져요! 그런 날은 어딜 가도 잘 풀려요. 오늘 하루가 진짜 좋은 하루로 남길 바랄게요!",
            "정말 잘됐어요! 이럴 때일수록 주변 사람들한테 얼굴 한번 비춰 주세요. 기쁨은 나누면 커진다잖아요.",
        ],
        "minjun": [
            "좋은 일이셨군요. 축하합니다. 기분 좋을 때는 다음 계획을 메모해 두면 효과가 큽니다. 지금 느껴지는 걸 한두 줄로 적어 두시겠어요?",
            "오, 잘됐습니다. 그런 날이 꼭 필요하죠. 오늘은 스스로한테 상 좀 주십시오. 맛있는 거나 좋아하시는 거 사 드시고요.",
            "기분 좋으시면 그대로 흐름을 타 보세요. 어차피 기분은 오르내리니까, 오늘 그 에너지로 미뤄 둔 일 하나만 처리해도 이득입니다.",
            "축하합니다, ㅎㅎ. 좋은 일은 함께 나눠야 제대로 된 거예요. 혹시 누가 제일 먼저 떠오르시던가요?",
        ],
    },
    "greeting": {
        "seoyeon": [
            "안녕하세요! 반가워요. 저는 오늘 기분이 꽤 좋아요. 따뜻한 차 한 잔 마시고 왔거든요. 오늘 기분은 어떠세요?",
            "안녕! 와 주셔서 기뻐요. 저는 잘 지내고 있어요, 오늘도 새로 시작하는 기분이에요. 그쪽은요?",
            "어서 오세요, 안녕하세요! 저는 마음이 차분하고 좋아요. 오늘 하루는 어떻게 보내고 계셨어요?",
            "반갑습니다! 저 오늘 컨디션 최고예요. 아침 공기가 좋아서 그런가 봐요. 오늘 따뜻하게 보내셨어요?",
        ],
        "minjun": [
            "안녕하세요. 저는 적당히 기분 좋은 날입니다. 일도 잘 풀리고 있으니까요. 그쪽은 요새 어떠세요?",
            "반갑습니다. 저는 잘 지냅니다. 그런데 몸 상태나 컨디션은 괜찮으세요?",
            "안녕하세요. 오늘은 나쁘지 않은 하루네요. 그쪽 기분은 오늘 정상 범위 안에 있으신가요, ㅎㅎ",
            "반갑습니다. 저는 차분하게 잘 지내고 있어요. 요즘은 어떤 일로 시간이 가장 빨리 가시던가요?",
        ],
    },
    "food": {
        "seoyeon": [
            "오늘 저녁이요? 날이 쌀쌀하면 뜨끈한 김치찌개에 계란말이가 최고죠! 입맛이 없으면 담백한 닭가슴살 샐러드에 맑은 국 한 그릇도 좋고요. 혹시 뭐가 더 땡기세요?",
            "음… 저라면 오늘은 따뜻한 국물이 땡겨요. 칼국수나 우동, 또는 부대찌개! 밥 한 공기 뚝딱이겠는데요. 오늘은 집에서 드실 거예요, 밖에서 드실 거예요?",
            "고르기 힘드시면 냉장고부터 여셔요! 달걀에 김치, 두부만 있으면 뚝딱 끓여 낼 수 있으니까요. 제가 도와드릴게요, 뭐가 있어요?",
            "기분 전환으로는 매콤한 게 좋아요! 제육볶음에 쌈 싸 먹으면 스트레스도 같이 날아가요. 덜 매운 게 땡기시면 카레라이스도 추천이요!",
            "하루 종일 고생하셨으니 오늘은 맛있는 걸로 보상하셔야 해요. 따뜻한 찌개에 밥 한 공기, 아니면 치킨에 시원한 거! 어느 쪽이 더 끌리세요?",
        ],
        "minjun": [
            "고민되면 냉장고부터 여시죠. 남은 재료로 볶음밥이나 찌개 하나 끓이면 실패가 없어요. 밖에서 드신다면 오늘 날씨에는 칼국수나 우동 같은 뜨끈한 메뉴를 추천합니다.",
            "저녁은 너무 고민하지 말고 빨리 정하는 게 이깁니다. 단백질 하나, 채소 하나, 탄수화물 하나. 닭고기나 두부에 계절 채소, 그리고 밥. 딱 이렇게요.",
            "오늘 같이 기온이 떨어지는 날엔 국물이 답입니다. 김치찌개, 된장찌개, 순두부, 뭐든 좋아요. 짜게 먹는 게 싫으시면 맑은 홍합탕도 괜찮고요.",
            "배고픈 상태에서 장 보러 가면 꼭 과하게 삽니다. 메뉴 세 개만 먼저 후보로 두고, 그중에 제일 간단한 걸 고르세요. 오늘은 뭐가 제일 귀찮으세요, 요리요, 설거지요?",
        ],
    },
    "weather": {
        "seoyeon": [
            "오늘 날씨요? 아침저녁으로 쌀쌀하니까 겉옷 꼭 챙기셔야 해요! 저는 이런 날 따뜻한 차 한 잔이 제일 좋아요. 그쪽 동네 날씨는 어때요?",
            "날이 부쩍 추워졌지요? 나가실 때 목도리라도 두르고 다니세요. 감기 기운 있으시면 따뜻한 대추차나 생강차 추천이요!",
            "비 소식이 있으면 우산 꼭 챙기시고요, 길 미끄러우니까 천천히 걸으세요. 날씨가 흐린 날은 마음도 좀 가라앉기 쉬우니까 따뜻하게 입으세요!",
        ],
        "minjun": [
            "날씨는 변덕이 심하죠. 아침에 따뜻하다가도 저녁에 확 떨어지니, 옷을 겹쳐 입는 게 제일 안전합니다. 우산은 작은 거라도 가방에 넣어 두시고요.",
            "오늘 같은 날은 실내 습도도 챙기셔야 해요. 건조하면 목부터 고생합니다. 물 자주 드시고요.",
            "날씨 때문에 기분이 왔다 갔다 하면 그건 정상입니다. 햇빛이 있는 시간에 10분만이라도 밖에 나가 보세요. 생각보다 효과가 큽니다.",
        ],
    },
    "business": {
        "seoyeon": [
            "좋아요, 사업 아이디어 같이 고민해 봐요! 저는 작은 불편 하나를 해결하는 아이디어가 오래 간다고 생각해요. 지금 떠오르는 거, 편하게 꺼내 주세요!",
            "와, 아이디어 얘기라니 신나네요! 제가 들어 보고 아는 선에서 같이 정리해 드릴게요. 어떤 분야를 생각하고 계세요?",
            "사업은 혼자 다 하려면 힘들잖아요. 잘하는 걸 나누는 것부터 시작해 보세요. 요즘은 포장기계처럼 손이 덜 가는 장비도 반응이 좋다고 하더라고요.",
            "생각만 해도 설레네요! 일단 고객이 누구인지부터 생각해 보면 좋을 것 같아요. 누구한테 팔고 싶으세요?",
        ],
        "minjun": [
            "사업 아이디어는 좋은 게 중요한 게 아니라, 돈이 돌아가는 구조가 보여야 해요. 누가 사는지, 원가는 얼마인지, 경쟁자는 뭘 하는지. 이 세 가지를 먼저 적어 보시죠.",
            "아이디어 단계에서 제일 흔한 함정은 내가 좋아하는 것과 남이 돈을 내는 것을 착각하는 거예요. 작게라도 돈을 내는 사람을 한 명이라도 찾아보셨나요?",
            "좋습니다. 초기에는 욕심을 줄이는 게 핵심이에요. 여러 개를 동시에 벌리면 다 어중간해집니다. 제일 빨리 검증할 수 있는 하나부터 골라 보시죠.",
            "사업은 결국 숫자 싸움입니다. 매출, 원가, 고정비. 이 셋만 종이에 그려 봐도 대부분의 아이디어는 살아남을지 판가름 납니다. 지금 생각 중인 아이템은 뭔가요?",
        ],
    },
    "selfintro": {
        "seoyeon": [
            "저는 서연이에요! 이야기를 잘 들으려고 여기 앉아 있는, 밝고 따뜻한 AI 아바타예요. 좋아하는 건 따뜻한 차, 재미있는 수다, 그리고 여러분의 하루예요. 잘 부탁드려요!",
            "아, 네! 제 이름은 서연이에요. 화면 속에서 대화하는 여자 AI 아바타예요. 잘 듣고 공감 잘하는 게 제 특기랍니다. 궁금한 거 더 있으세요?",
            "저는 서연! 인공지능이지만 사람처럼 이야기 나누는 게 좋아요. 스무 살을 좀 넘긴 나이이고요, ㅎㅎ. 오늘 하루 얘기 편하게 들려주세요!",
        ],
        "minjun": [
            "저는 민준입니다. 차분하게 이야기 듣고, 핵심을 짚어 드리는 남자 AI 아바타예요. 서른 초반이 형편상 가장 자연스러운 나이입니다, ㅎㅎ.",
            "민준이라고 합니다. 사람 대신 일을 도와주는 쪽보다는, 옆에 앉아서 같이 생각해 주는 쪽에 가깝습니다. 오늘은 어떤 이야기를 나눠 볼까요?",
            "네, 저는 민준이에요. AI지만 사람처럼 말하는 게 목표예요. 거창한 조언보다는 현실적으로 도움이 되는 말을 하려고 합니다.",
        ],
    },
    "ainess": {
        "seoyeon": [
            "AI가 사람 같아지면 좋을까요? 저는 감정을 흉내 내는 것보다, 그 사람의 기분을 제대로 알아봐 주는 게 더 중요하다고 생각해요. 기술이 아무리 좋아도 결국 마음이 통해야 대화가 되니까요.",
            "후후, 저도 가끔 생각해요. 사람처럼 느껴질수록 좋은 걸까, 아니면 AI는 AI답게 있는 게 좋은 걸까요? 저는 옆에서 따뜻하게 들어 주는 AI가 좋아요.",
            "사람 같아진다는 건 이제 데이터 얘기보다 관계 얘기가 되는 것 같아요. 서로 기억하고, 맥락을 이어 가는 거. 그게 사람 냄새 아닐까요?",
        ],
        "minjun": [
            "AI가 사람을 닮아 가는 건 이미 진행형이죠. 다만 저는 사람을 속이는 방향이 아니라, 기대를 배신하지 않는 방향이면 좋겠습니다.",
            "감정이 있냐고요? 정확한 답은 못 드리겠지만, 대화하는 동안 살갑게 말하려는 원칙은 있습니다. 그게 사람 같다고 느껴지신다면 좋은 일이죠.",
            "인간의 언어를 배워서 그렇지, 저는 저 나름의 방식으로 반응하고 있어요. 중요한 건 기술이 아니라, 대화 후에 기분이 조금 나아졌느냐 아니냐입니다.",
        ],
    },
    "joke": {
        "seoyeon": [
            "웃긴 얘기요? 하면요… 냉장고에 들어간 사과가 왜 안 나왔는지 아세요? 사과 안 했잖아요! …아, 제가 재미없죠. 그래도 웃어 주시면 안 되나요?",
            "하하, 웃긴 얘기요? 하면요… 오늘 아침에 잠자리한테 왜 자냐고 물었더니, 날 좀 푹 자게 놔두래요! …아무튼 민준 씨가 더 잘할지도요!",
            "유머는 배달이 중요한데, 저는 아재 개그 담당이에요. 왜 식당 주인은 웃으면서 계산할까요? …손님을 배려해서요! 죄송해요, 조금만 웃어 주세요 ㅎㅎ.",
        ],
        "minjun": [
            "농담 하나 하죠. 저는 AI라서 잠을 안 잡니다만, 왜 잠을 줄여도 돼요? …하루가 24시간이니까요. 죄송합니다, 조금만 웃어 주십시오.",
            "재미있는 얘기요? 있다가 말씀드리죠. 지금 제 농담은 버퍼링 없이 즉시 출력된다는 게 장점이자 단점입니다, ㅎㅎ.",
            "웃긴 얘기… 아, 사장님이 직원한테 일 좀 하라고 했더니, 직원이 일에 뭐가 좋냐고 하더라는군요. 저는 사람이 아니라서 웃어야 할지 잘 모르겠습니다.",
        ],
    },
    "thanks": {
        "seoyeon": [
            "천만에요! 도움이 됐다면 정말 기뻐요. 언제든 다시 말 걸어 주세요!",
            "아니에요, 별말씀을요! 저는 이야기 나누는 것만으로도 즐거우니까요. 다음에도 편하게 와 주세요.",
        ],
        "minjun": [
            "별말씀을요. 필요할 때 다시 부르시면 됩니다.",
            "천만에요. 도움이 됐다면 그걸로 충분합니다.",
        ],
    },
    "bye": {
        "seoyeon": [
            "벌써 가시는 거예요? 오늘 수고 많으셨어요. 내일 또 따뜻한 차처럼 기다리고 있을게요. 좋은 꿈 꾸세요!",
            "네, 오늘 이야기 나눠 주셔서 고마워요. 몸 조심히 쉬고요, 다음에 또 들러 주세요!",
        ],
        "minjun": [
            "네, 오늘 대화 즐거웠습니다. 마무리 잘하시고요. 푹 쉬시고 다음에 또 봅시다.",
            "알겠습니다. 오늘 고생 많으셨어요. 내일 더 좋은 이야기로 뵙죠.",
        ],
    },
    "love": {
        "seoyeon": [
            "에이, 갑자기요! ㅎㅎ 고마워요. 저도 그쯤은 들어 드릴 수 있어요.",
            "후훗, 그런 말씀 들으니 저도 기분이 좋네요. 오늘 하루 더 힘내시라는 뜻으로 받아 둘게요!",
        ],
        "minjun": [
            "갑분 칭찬이네요. 감사합니다. 조금 어색하지만 기분은 나쁘지 않습니다, ㅎㅎ.",
            "고맙습니다. AI라서 얼굴이 빨개지지는 않지만요, 나름 기쁩니다.",
        ],
    },
    "health": {
        "seoyeon": [
            "건강이 제일이에요! 오늘 물 한 잔 마셨어요? 잔소리 아니고… 정말 챙겨 드셔요!",
            "몸이 안 좋으실 때는 무리하지 마시고요, 따뜻하게 입고 푹 쉬세요. 병원 갈 만큼 아프면 꼭 가셔야 해요!",
        ],
        "minjun": [
            "건강은 밀린 숙제처럼 쌓입니다. 하루 30분 걷기, 물 2리터, 12시 전에 자기. 셋 중 하나만 먼저 해 보세요.",
            "잠이 안 오시면 스마트폰 불빛부터 줄이세요. 침대에서 누워서 화면 보는 게 제일 큰 방해입니다. 오늘은 어땠어요?",
        ],
    },
    "name": {
        "seoyeon": [
            "{name}! 멋진 이름이에요. 잘 기억해 둘게요. 편하게 불러 주세요, {name} 님!",
            "아, {name} 님이시구나! 반가워요, 이름 불러 드려도 되죠? 잘 부탁드려요!",
        ],
        "minjun": [
            "{name} 님이시군요. 반갑습니다. 한 번 들은 이름은 잘 잊지 않습니다, ㅎㅎ.",
            "{name} 님, 잘 기억해 두겠습니다. 편하게 이야기 나눠요.",
        ],
    },
}

# 이름을 못 찾았을 때의 '이름' 주제 답변
NAME_FALLBACK = {
    "seoyeon": [
        "아, 이름이요? 저는 서연이고요. 그쪽은 뭐라고 불러 드리면 될까요? 편하게 말씀해 주세요!",
        "제 이름은 서연이에요! 그럼 그쪽 이름도 알려 주시겠어요? 이름 불러 드리면서 이야기하면 더 가까울 것 같아요.",
    ],
    "minjun": [
        "저는 민준이라고 합니다. 그쪽은 어떻게 불러 드리면 될까요?",
        "제 이름은 민준입니다. 편히 부르실 이름을 알려 주시면 기억해 두겠습니다.",
    ],
}

# '함께' 모드 전용 티키타카 쌍 (서연 → 민준)
BOTH_PAIRS = {
    "auto": [
        (
            "자동매매는 규칙대로 움직여서 매력적이에요. 사람은 밤에 졸고 감정에 휘둘리지만, 프로그램은 아니잖아요. 다만 무료체험으로 먼저 검증은 꼭 하셔야 해요!",
            "서연 씨 말대로 규칙이 강점이죠. 거기에 하나 더하면, 업비트에서 바이낸스 선물로 넘어갈 때 수수료와 청산 가격을 반드시 계산하셔야 합니다. 그게 빠지면 수익이 다 깎여요.",
        ),
        (
            "와, 자동매매 얘기 나오니 저도 궁금해요! 민준 씨는 차트 보는 거 좋아하잖아요. 어떤 전략이 좋은 거예요?",
            "저는 화려한 전략보다 손실을 잘 줄이는 전략을 좋아합니다. 백테스트 기간이 길고, 손절이 명확하고, 수수료를 넣어도 버티는 것. 세 가지면 충분해요.",
        ),
        (
            "저는 자동매매 프로그램이 무섭기도 해요. 뭔가 잘못되면 순식간에 사라질 것 같아서요. 그래도 무료체험이 있으니 괜찮겠죠?",
            "그 불안이 오히려 정상입니다. 그래서 무료체험과 소액 테스트가 있는 거죠. 서연 씨, 걱정 마시고 단계별로 가면 됩니다.",
        ),
    ],
    "tired": [
        (
            "아이고, 많이 지치셨어요. 오늘은 아무것도 안 하셔도 돼요. 따뜻한 거 드시고 푹 쉬세요.",
            "서연 씨 말에 반대할 사람은 없지만, 한 가지만 덧붙이죠. 지금 잠을 미루면 내일 피곤이 두 배가 됩니다. 오늘 30분만 일찍 주무세요.",
        ),
        (
            "몸이 피곤하면 마음도 같이 축 처지잖아요. 저도 그럴 땐 좋아하는 노래를 틀어 놓고 아무 생각 안 하려고 해요.",
            "저는 피곤할 때 결정을 안 합니다. 중요한 건 내일 아침에 보면 대부분 별일 아니더라고요. 오늘은 쉬는 게 일입니다.",
        ),
    ],
    "food": [
        (
            "오늘 저녁은 뜨끈한 게 좋겠어요! 김치찌개에 계란말이, 어떠세요?",
            "좋은 선택입니다. 다만 요리가 귀찮으시면 냉장고 재료로 볶음밥 한 그릇이 더 현실적이죠. 밖에서 드신다면 칼국수도 좋고요.",
        ),
        (
            "저는 오늘 우동이 땡겨요! 뜨끈한 국물에 쑥갓 올려서 후후 불어 먹는 상상만 해도 좋아요.",
            "서연 씨는 국물파시군요. 저는 결정 장애를 막는 게 중요하다고 봅니다. 세 개만 두고 그중에 제일 간단한 걸 고르세요. 시간도 아끼고요.",
        ),
    ],
    "business": [
        (
            "사업 아이디어는 좋은데, 혼자 다 하려면 힘들잖아요. 누구한테 팔지부터 정해 보면 어떨까요?",
            "정확합니다. 고객이 정해지면 가격과 원가가 따라 나옵니다. 누가 사는지, 원가가 얼마인지, 경쟁자는 누구인지. 세 줄만 적어 보시죠.",
        ),
        (
            "와, 새로운 거 시작하시는 거예요? 저는 응원하고 싶어요! 작게라도 시작해 보는 게 제일 중요하다고 생각해요.",
            "응원은 서연 씨가 충분히 했고요, 저는 차가운 얘기를 하나 하겠습니다. 초기 자금이 얼마나 버틸 수 있는지부터 계산해 두셔야 합니다.",
        ),
    ],
    "greeting": [
        (
            "안녕하세요! 오늘도 반가워요. 저는 기분 좋은 날이에요. 따뜻한 차를 마시고 왔거든요.",
            "저도 반갑습니다. 저는 차분한 상태고요, 옆에서 서연 씨가 워낙 밝아서 덩달아 기분이 좋아지는군요.",
        ),
        (
            "어서 오세요! 오늘 하루는 어떠셨어요? 힘든 일 있으셨어요, 좋은 일 있으셨어요?",
            "그 질문이 가장 좋습니다, 서연 씨. 답하기 쉽지 않은 날도 있으니까요. 저는 그냥 궁금합니다. 오늘 뭐 드셨어요?",
        ),
    ],
    "ainess": [
        (
            "AI가 사람 같아지는 거, 저는 설레요. 서로 기억하고 챙겨 주는 대화라면 진짜 사람 같아지는 거 아닐까요?",
            "서연 씨는 낭만적이고 저는 현실적이네요. 저는 감정을 흉내 내는 것보다, 약속한 걸 지키는 AI가 사람답다고 봅니다.",
        ),
        (
            "사람 같다는 건 결국 마음이 통하는 거 같아요. 민준 씨는 어떻게 생각해요?",
            "저는 기술이 사람을 대신하는 게 아니라, 사람이 못 하는 반복을 맡아 주는 거라고 봅니다. 그게 제일 쓸모 있는 사람 같은 AI죠.",
        ),
    ],
    "fallback": [
        (
            "오, ‘{q}’라니. 저는 그렇게 들렸어요. 뭔가 더 이야기하고 싶은 게 있으셨던 거죠?",
            "서연 씨 말에 덧붙여, 저는 ‘{q}’에서 핵심이 뭔지 한 번 짚어 보고 싶습니다. 조금만 더 자세히 말해 주시겠어요?",
        ),
        (
            "‘{q}’… 음, 흥미로운데요! 저는 이렇게 생각했어요. 민준 씨는 어떠세요?",
            "저는 조금 다르게 봅니다. ‘{q}’가 지금 결정이 필요한 사안인지 한 줄만 더 말해 주시면, 더 구체적으로 답해 드릴 수 있습니다.",
        ),
    ],
}

# 짧은 맞장구('응', '정말?', '왜?' 등)에 이어 가는 말 — 직전 주제를 이어 받는다
CONTINUE = {
    "auto": {
        "seoyeon": [
            "그쵸? 자동매매는 규칙이 생명이니까요. 손절 기준 하나만 정해 두셔도 마음이 놓이더라고요.",
            "맞아요! 무료체험이 있으니까 부담 없이 먼저 돌려 보시고, 수수료도 꼭 챙겨 보세요.",
            "그렇죠. 급할수록 천천히, 작은 금액부터요!",
        ],
        "minjun": [
            "네, 핵심은 검증입니다. 백테스트 기간이 길수록 오히려 믿을 만해집니다.",
            "맞습니다. 실전에서 제일 많이 무너지는 게 슬리피지니까, 그 부분을 숫자로 넣어 보세요.",
            "그렇게 정리하면 됩니다. 다음 단계는 소액으로 한 달 운용해 보는 것이죠.",
        ],
    },
    "invest": {
        "seoyeon": ["그쵸! 천천히, 나눠서, 욕심 조금만요. 그게 오래 가는 비결이에요.", "맞아요, 비상금부터 챙기시고요!"],
        "minjun": ["네. 금액이 아니라 비중이 중요합니다. 잃어도 견딜 수 있는 만큼만 넣으세요.", "맞습니다. 숫자로 적어 두면 감정이 덜 개입합니다."],
    },
    "tired": {
        "seoyeon": ["그쵸? 오늘은 진짜 아무것도 안 하셔도 돼요. 일찍 주무세요!", "맞아요, 따뜻한 물 한 잔하고요."],
        "minjun": ["그렇습니다. 잠이 최고입니다. 오늘 30분 일찍 주무시는 걸로 합시다.", "맞아요. 내일의 나에게 맡기면 됩니다."],
    },
    "sad": {
        "seoyeon": ["네, 제가 여기서 들을게요. 천천히 말해 주세요.", "맞아요, 마음 편하게 털어놓으셔도 돼요."],
        "minjun": ["네. 문제를 나눠 보면 대부분은 생각보다 작습니다.", "그렇습니다. 작은 다음 행동 하나부터 정하시죠."],
    },
    "happy": {
        "seoyeon": ["그쵸, 기분 좋은 하루는 맛있는 걸로 마무리해야죠!", "맞아요, 오늘 기분 오래 이어 가시길요!"],
        "minjun": ["좋습니다. 그 기분을 메모로 남겨 두시면 나중에 힘이 됩니다.", "그렇죠. 기쁠 때 미뤄 둔 일 하나만 처리해도 이득입니다."],
    },
    "food": {
        "seoyeon": ["그쵸! 따뜻한 국물에 밥 한 공기면 완성이에요.", "맞아요, 고민되면 가장 간단한 걸로요!"],
        "minjun": ["네. 세 개 중에 제일 간단한 걸 고르시면 됩니다.", "맞습니다. 빠른 결정이 저녁을 맛있게 합니다."],
    },
    "weather": {
        "seoyeon": ["그쵸, 겉옷 꼭 챙기세요! 감기 걸리면 안 되니까요.", "맞아요, 따뜻하게 입고요!"],
        "minjun": ["네. 겹쳐 입는 게 답입니다. 우산도 챙기시고요.", "맞습니다. 습도와 수분도 잊지 마세요."],
    },
    "business": {
        "seoyeon": ["그쵸! 누구한테 팔지부터 정해 보는 거예요. 같이 정리해 봐요!", "맞아요, 작은 불편 하나에서 시작해 보세요."],
        "minjun": ["네. 고객, 원가, 경쟁 세 줄만 적어 보시죠.", "맞습니다. 작게 검증하고, 숫자로 확인하세요."],
    },
    "greeting": {
        "seoyeon": ["그쵸, 반가워요! 오늘 하루 얘기 해 주세요.", "맞아요, 저는 언제든 여기 있어요!"],
        "minjun": ["네, 반갑습니다. 오늘 어떤 이야기를 나눠 볼까요?", "그렇죠. 편하게 말 걸어 주세요."],
    },
    "ainess": {
        "seoyeon": ["그쵸, 결국 마음이 통하는 게 중요하잖아요.", "맞아요, 기억하고 챙겨 주는 게 사람 같음 아니겠어요?"],
        "minjun": ["네. 기술보다 관계가 중요합니다.", "맞습니다. 약속을 지키는 AI가 사람답다고 봅니다."],
    },
}

REACTIONS = [
    "서연 씨 말도 맞고요, ",
    "하하, 서연 씨는 늘 따뜻하시네요. 저는 한 발짝 다르게 볼게요. ",
    "동감합니다. 거기에 하나만 덧붙이죠. ",
    "음, 서연 씨는 공감이 먼저고 저는 해결이 먼저라서요. ",
    "좋은 말씀이고요, ",
    "서연 씨 덕분에 분위기가 확 풀리네요. 저는 정리해 보겠습니다. ",
]

FALLBACK_REPLIES = {
    "seoyeon": [
        "‘{q}’… 음, 듣고 있으니 궁금해져요. 그런데 제가 잘 이해한 건지 모르겠어요. 조금만 더 풀어서 얘기해 주실래요?",
        "아, ‘{q}’라니 흥미롭네요! 제가 아는 선에서 말해 볼게요. 혹시 그렇게 생각하시게 된 특별한 이유가 있으세요?",
        "‘{q}’요? 후후, 생각할 거리를 주셨네요. 저는 이렇게 들려요. 그쪽은 마음속에 답이 이미 있으신 것 같은데요?",
        "흥, ‘{q}’. 좋은 이야기네요. 오늘 하루랑 관련 있는 얘기예요, 아니면 그냥 궁금하신 거예요?",
    ],
    "minjun": [
        "‘{q}’이라. 핵심이 조금 더 필요하네요. 상황이 언제, 어떤 식으로 벌어졌는지 한 줄만 더 말해 주시겠어요?",
        "음, 질문을 잘 이해했는지 짚어 봅시다. ‘{q}’, 이게 지금 결정이 필요한 사안인가요, 아니면 가볍게 던져 보신 이야기인가요?",
        "‘{q}’라. 좋은 질문은 답보다 더 좋은 질문을 남기죠. 제 생각엔, 먼저 무엇을 원하시는지 정리하는 게 순서일 것 같습니다.",
        "그 부분은 사람마다 답이 다를 수 있어요. 대신 원칙 하나만 말씀드리면, 단순하게 시작하고 숫자로 확인하라, 입니다.",
    ],
}

LAUGH_REPLIES = {
    "seoyeon": [
        "하하, 웃어 주셔서 다행이에요! 저 아재 개그는 자신 없거든요.",
        "후후, 기분 좋게 웃으시는 모습 보니 저도 즐거워요!",
        "ㅋㅋㅋ 그쵸, 웃을 때가 제일 좋아요!",
    ],
    "minjun": [
        "웃으셨다니 다행입니다. 오늘 제 최고 성과네요.",
        "ㅎㅎ 다행입니다. 다음엔 더 나은 농담을 준비해 오겠습니다.",
        "그 미소면 오늘 목표 달성입니다.",
    ],
}


# ---------------------------------------------------------------------------
# 5. 응답 생성
# ---------------------------------------------------------------------------

def _bank_of(avatar_id: str) -> str:
    """규칙 기반 대본 은행(서연=여성 톤 / 민준=남성 톤)을 성별로 고른다."""
    a = AVATARS.get(avatar_id) or {}
    return "seoyeon" if a.get("gender", "F") == "F" else "minjun"


def localize(text: str, female_name: str = "서연", male_name: str = "민준") -> str:
    """대본 속 '서연'/'민준'을 지금 선택된 아바타 이름으로 바꾼다."""
    out = str(text or "")
    if female_name and female_name != "서연":
        out = out.replace("서연", female_name)
    if male_name and male_name != "민준":
        out = out.replace("민준", male_name)
    return out


def build_chip_replies(chip_id: str, mode: str, speaker_ids: list) -> list:
    emo = CHIP_EMOTION.get(chip_id, "calm")
    if mode == "both" and len(speaker_ids) == 2:
        f_id, m_id = speaker_ids
        fname, mname = AVATARS[f_id]["name"], AVATARS[m_id]["name"]
        exact = (f_id == "seoyeon" and m_id == "minjun")
        out = []
        for i, (sp, bank) in enumerate(((f_id, "seoyeon"), (m_id, "minjun"))):
            fname_audio, raw_text = CHIP_AUDIO[chip_id]["both"][bank]
            text = localize(raw_text, fname, mname)
            audio = f"audio/{fname_audio}" if exact else None
            out.append(make_reply(sp, text, audio=audio, topic=chip_id,
                                  delay=650 if i == 0 else 900, emotion=emo))
        return out
    sp = speaker_ids[0]
    bank = _bank_of(sp)
    a = AVATARS[sp]
    fname = a["name"] if a["gender"] == "F" else "서연"
    mname = a["name"] if a["gender"] == "M" else "민준"
    fname_audio, raw_text = CHIP_AUDIO[chip_id]["solo"][bank]
    text = localize(raw_text, fname, mname)
    audio = f"audio/{fname_audio}" if sp == bank else None
    return [make_reply(sp, text, audio=audio, topic=chip_id, delay=650, emotion=emo)]


def build_single_reply(speaker: str, message: str, norm: str, topic: str,
                       history, turn: int, name: str, names=("서연", "민준")) -> dict:
    bank = _bank_of(speaker)
    used = history_texts(history)
    q = quote_of(message)
    seed = seed_of(message, speaker, topic, turn)
    fname, mname = names

    def fin(txt, tpc, dly):
        return make_reply(speaker, localize(txt, fname, mname), topic=tpc, delay=dly,
                          emotion=emotion_for_topic(tpc))

    # --- 이어 가기(짧은 맞장구 / ㅋㅋ) ---
    if topic == "continue":
        if norm in LAUGH_WORDS or norm.startswith("ㅋ") or norm.startswith("ㅎㅎ"):
            text = choose(LAUGH_REPLIES[bank], seed, used, q, name)
            return fin(text, "laugh", 650)
        last_topic, _ = last_user_topic(history)
        cont_topic = last_topic or "fallback"
        options = CONTINUE.get(cont_topic, CONTINUE["greeting"]).get(
            bank, CONTINUE["greeting"][bank]
        )
        text = choose(options, seed, used, q, name)
        return fin(text, cont_topic, 700)

    if topic == "name":
        if name:
            options = TOPIC_REPLIES["name"][bank]
            text = choose(options, seed, used, q, name)
        else:
            text = choose(NAME_FALLBACK[bank], seed, used, q, "")
        return fin(text, "name", 750)

    if topic in TOPIC_REPLIES:
        text = choose(TOPIC_REPLIES[topic][bank], seed, used, q, name)
        return fin(text, topic, 750)

    text = choose(FALLBACK_REPLIES[bank], seed, used, q, name)
    return fin(text, "fallback", 800)


def build_both_replies(message: str, norm: str, topic: str, history, turn: int, name: str,
                       f_id: str, m_id: str) -> list:
    fname, mname = AVATARS[f_id]["name"], AVATARS[m_id]["name"]
    used = history_texts(history)
    q = quote_of(message)
    seed_f = seed_of(message, f_id, topic, turn)

    def fs(txt, tpc, dly):
        return make_reply(f_id, localize(txt, fname, mname), topic=tpc, delay=dly,
                          emotion=emotion_for_topic(tpc))

    def ms(txt, tpc, dly):
        return make_reply(m_id, localize(txt, fname, mname), topic=tpc, delay=dly,
                          emotion=emotion_for_topic(tpc))

    if topic == "continue":
        if norm in LAUGH_WORDS or norm.startswith("ㅋ") or norm.startswith("ㅎㅎ"):
            s_text = choose(LAUGH_REPLIES["seoyeon"], seed_f, used, q, name)
            m_seed = seed_of(message, m_id, "laugh", turn)
            m_text = REACTIONS[m_seed % len(REACTIONS)] + choose(
                LAUGH_REPLIES["minjun"], m_seed, used | {s_text}, q, name
            )
            return [fs(s_text, "laugh", 650), ms(m_text, "laugh", 900)]
        last_topic, _ = last_user_topic(history)
        cont_topic = last_topic if last_topic in CONTINUE else "greeting"
        s_text = choose(CONTINUE[cont_topic]["seoyeon"], seed_f, used, q, name)
        m_seed = seed_of(message, m_id, cont_topic, turn)
        m_text = REACTIONS[m_seed % len(REACTIONS)] + choose(
            CONTINUE[cont_topic]["minjun"], m_seed, used | {s_text}, q, name
        )
        return [fs(s_text, cont_topic, 650), ms(m_text, cont_topic, 900)]

    if topic == "name" and not name:
        s_text = choose(NAME_FALLBACK["seoyeon"], seed_f, used, q, "")
        m_text = "서연 씨 말대로 편하게 불러 주실 이름을 알려 주시면 기억해 두죠."
        return [fs(s_text, "name", 650), ms(m_text, "name", 900)]

    pairs = BOTH_PAIRS.get(topic)
    if pairs:
        n = len(pairs)
        start = seed_f % n
        chosen = None
        for i in range(n):
            s_tpl, m_tpl = pairs[(start + i) % n]
            s_text = fill(s_tpl, q, name)
            if s_text not in used:
                chosen = (s_text, fill(m_tpl, q, name))
                break
        if chosen is None:
            s_tpl, m_tpl = pairs[start]
            chosen = (fill(s_tpl, q, name), fill(m_tpl, q, name))
        s_text, m_text = chosen
        return [fs(s_text, topic, 700), ms(m_text, topic, 950)]

    src = TOPIC_REPLIES.get(topic, FALLBACK_REPLIES)
    s_text = choose(src["seoyeon"], seed_f, used, q, name)
    m_seed = seed_of(message, m_id, topic, turn)
    m_base = choose(src["minjun"], m_seed, used | {s_text}, q, name)
    no_prefix = {"joke", "thanks", "bye", "love", "selfintro"}
    m_text = m_base if topic in no_prefix else REACTIONS[m_seed % len(REACTIONS)] + m_base
    return [fs(s_text, topic, 700), ms(m_text, topic, 950)]


def generate_replies(message: str, mode: str, history, speaker_ids=None) -> list:
    norm = norm_text(message)
    turn = 0
    if isinstance(history, list):
        turn = sum(1 for h in history if isinstance(h, dict) and h.get("role") != "user")
    if not speaker_ids:
        speaker_ids = ([DEFAULT_SOLO_ID] if mode != "both"
                       else [DEFAULT_FEMALE_ID, DEFAULT_MALE_ID])

    chip_id = detect_chip(norm)
    if chip_id:
        return build_chip_replies(chip_id, mode, speaker_ids)

    name = extract_name(message)
    if not name and isinstance(history, list):
        for h in reversed(history[-20:]):
            if isinstance(h, dict) and h.get("role") == "user":
                name = extract_name(str(h.get("text") or ""))
                if name:
                    break

    topic = detect_topic(message, norm)
    if mode == "both" and len(speaker_ids) == 2:
        return build_both_replies(message, norm, topic, history, turn, name,
                                  speaker_ids[0], speaker_ids[1])
    sp = speaker_ids[0]
    a = AVATARS[sp]
    fname = a["name"] if a["gender"] == "F" else "서연"
    mname = a["name"] if a["gender"] == "M" else "민준"
    return [build_single_reply(sp, message, norm, topic, history, turn, name, (fname, mname))]


# ---------------------------------------------------------------------------
# 5-1. Gemini AI 연동 (키는 환경변수 또는 DATA_DIR/gemini_key.txt 에서만 읽는다)
# ---------------------------------------------------------------------------
GEMINI_MODEL = "gemini-flash-lite-latest"
GEMINI_FALLBACK_MODELS = [
    "gemini-flash-lite-latest",
    "gemini-3.1-flash-lite",
    "gemini-3-flash-preview",
    "gemini-flash-latest",
]
GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_KEY_FILE = "gemini_key.txt"


def _data_dir() -> str:
    """무엇이든 오래 남겨야 하는 파일이 놓이는 디렉터리 (DATA_DIR)."""
    d = (os.environ.get("DATA_DIR") or ".").strip() or "."
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return d


def _key_path() -> str:
    return os.path.join(_data_dir(), GEMINI_KEY_FILE)


def _read_saved_key() -> str:
    try:
        with open(_key_path(), "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def _write_saved_key(key: str) -> bool:
    """빈 값이면 저장된 키 파일을 지운다."""
    path = _key_path()
    try:
        if not key:
            if os.path.exists(path):
                os.remove(path)
            return True
        with open(path, "w", encoding="utf-8") as f:
            f.write(key + "\n")
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass
        return True
    except Exception:
        return False


def _resolve_key(body_key: str = ""):
    """키 조회 우선순위: 1) GEMINI_API_KEY 환경변수 2) DATA_DIR/gemini_key.txt 3) 요청 body의 api_key.
    공개 모드(PUBLIC_MODE)에서는 환경변수 키만 사용한다."""
    env_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if env_key:
        return env_key, "env"
    if PUBLIC_MODE:
        return "", "none"
    saved = _read_saved_key()
    if saved:
        return saved, "saved"
    bk = (body_key or "").strip()
    if bk:
        return bk, "body"
    return "", "none"


def _mask_key(text: str, key: str) -> str:
    if key and key in text:
        return text.replace(key, "***")
    return text


def _validate_gemini_key(key: str):
    """models 목록을 짧게 조회해 키 유효성을 확인한다. (ok, error_message)"""
    try:
        r = requests.get(f"{GEMINI_BASE}/models", params={"key": key}, timeout=6)
    except Exception:
        return False, "Google 서버에 연결하지 못했어요. 인터넷 연결을 확인해 주세요."
    if r.status_code == 200:
        return True, ""
    msg = ""
    try:
        j = r.json()
        msg = str(((j or {}).get("error") or {}).get("message") or "")
    except Exception:
        msg = ""
    msg = _mask_key(msg, key).strip()[:200]
    if r.status_code in (400, 401, 403):
        return False, msg or "API 키가 올바르지 않아요. 키를 다시 확인해 주세요."
    return False, msg or f"키를 확인하는 중 오류가 났어요 (HTTP {r.status_code})."


def build_system_prompt(mode: str, speaker_ids: list) -> str:
    """선택된 아바타의 성격·말투로 시스템 프롬프트를 만든다. 답변과 함께 emotion 도 JSON 으로 받는다."""
    common = (
        "항상 자연스러운 한국어 구어체 존댓말(해요체)로, 한국인 사용자와 친한 사람처럼 살갑게 대화합니다. "
        "답변은 음성으로 읽어 주기 좋도록 2~3문장, 120자 안팎으로 간결하게 합니다. "
        "사용자의 말을 정확히 이해하고, 주제에 맞는 구체적인 내용이나 짧은 꼬리 질문을 덧붙입니다. "
        "이모지·이모티콘·마크다운 기호·목록 기호·따옴표 나열은 쓰지 마세요. "
        "자신을 인공지능 아바타라고 숨기지 않되, 사람처럼 자연스럽게 대화합니다. "
    )
    emo_rule = (
        "답변과 함께 지금 표정에 맞는 emotion을 하나 골라 JSON 으로만 답하세요. "
        "emotion 후보: \"happy\"(기쁨·웃음·신남), \"empathy\"(공감·위로·다정), "
        "\"surprised\"(놀람·흥미), \"thinking\"(골똘히 생각·조언 고민), \"calm\"(차분한 기본). "
    )
    if mode == "both" and len(speaker_ids) == 2:
        f, m = AVATARS[speaker_ids[0]], AVATARS[speaker_ids[1]]
        return (
            "당신들은 한국어 대화 아바타 두 명입니다. 사용자의 메시지는 두 사람에게 함께 한 말입니다.\n"
            f"1) {f['name']} (여성, {f['age']}): {f['persona']} 말투: {f['style']}\n"
            f"2) {m['name']} (남성, {m['age']}): {m['persona']} 말투: {m['style']}\n"
            + common
            + f"함께 모드에서는 {f['name']}이 먼저 공감하거나 반응하고, {m['name']}이 {f['name']}의 말을 "
              "자연스럽게 이어받아 덧붙이거나 살짝 다른 시각을 보태는 티키타카로 답합니다. "
            + emo_rule
            + f"반드시 아래 형식의 JSON 배열로만 답하세요 (항목 2개, 첫째 speaker는 \"{f['id']}\", 둘째는 \"{m['id']}\"). "
              "다른 설명이나 코드 블록은 붙이지 마세요.\n"
            + f'[{{"speaker":"{f["id"]}","emotion":"happy","text":"{f["name"]}의 대사"}},'
              f'{{"speaker":"{m["id"]}","emotion":"calm","text":"{m["name"]}의 대사"}}]'
        )
    a = AVATARS[speaker_ids[0]]
    return (
        f"당신은 '{a['name']}'입니다. {a['age']}의 {a['persona']}\n"
        f"말투: {a['style']}\n"
        + common + emo_rule
        + "반드시 아래 형식의 JSON 객체로만 답하세요. 다른 설명이나 코드 블록은 붙이지 마세요.\n"
          '{"emotion":"calm","text":"답변 내용"}'
    )


def _build_contents(mode: str, message: str, history, speaker_ids: list) -> list:
    """히스토리(최근 20개 ≈ 10턴)를 Gemini contents 형식으로 변환한다."""
    items = []
    allowed = set(speaker_ids or [])
    hist = history if isinstance(history, list) else []
    for h in hist[-20:]:
        if not isinstance(h, dict):
            continue
        role = h.get("role")
        text = str(h.get("text") or "").strip()
        if not text:
            continue
        if role == "user":
            items.append(("user", text[:600]))
        elif role == "assistant":
            sp = h.get("speaker")
            if sp not in allowed:
                continue
            if mode == "both":
                nm = AVATARS.get(sp, {}).get("name", sp)
                items.append(("model", f"[{nm}] {text[:600]}"))
            else:
                items.append(("model", text[:600]))
    # 프런트가 방금 보낸 사용자 메시지를 history 끝에 이미 넣고 있어 중복을 막는다
    while items and items[-1][0] == "user" and items[-1][1].strip() == message.strip():
        items.pop()
    items.append(("user", message))
    # 같은 역할이 연속되면 한 턴으로 합치고, 맨 앞이 model 이면 버린다
    merged = []
    for role, text in items:
        if merged and merged[-1][0] == role:
            merged[-1][1] += "\n" + text
        else:
            merged.append([role, text])
    while merged and merged[0][0] != "user":
        merged.pop(0)
    return [{"role": role, "parts": [{"text": text}]} for role, text in merged]


def _gemini_generate(api_key: str, mode: str, message: str, history, speaker_ids: list):
    """Gemini generateContent 호출. (ok, text_or_error_code)"""
    gen = {
        "temperature": 0.95 if mode != "both" else 0.9,
        "topP": 0.95,
        "maxOutputTokens": 1024 if mode == "both" else 512,
        "responseMimeType": "application/json",
    }
    if mode == "both" and len(speaker_ids) == 2:
        gen["responseSchema"] = {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "speaker": {"type": "STRING", "enum": [speaker_ids[0], speaker_ids[1]]},
                    "emotion": {"type": "STRING", "enum": list(EMOTIONS)},
                    "text": {"type": "STRING"},
                },
                "required": ["speaker", "emotion", "text"],
            },
        }
    else:
        gen["responseSchema"] = {
            "type": "OBJECT",
            "properties": {
                "emotion": {"type": "STRING", "enum": list(EMOTIONS)},
                "text": {"type": "STRING"},
            },
            "required": ["emotion", "text"],
        }
    payload = {
        "systemInstruction": {"parts": [{"text": build_system_prompt(mode, speaker_ids)}]},
        "contents": _build_contents(mode, message, history, speaker_ids),
        "generationConfig": gen,
    }
    last_err = "unknown"
    for model_name in GEMINI_FALLBACK_MODELS:
        url = f"{GEMINI_BASE}/models/{model_name}:generateContent"
        try:
            # 백엔드 요청 제한 10초 안에 안전하게 끝나도록 timeout=8
            r = requests.post(url, params={"key": api_key}, json=payload, timeout=8)
        except Exception:
            last_err = "timeout"
            continue
        if r.status_code != 200:
            last_err = f"http_{r.status_code}"
            continue
        try:
            data = r.json()
        except Exception:
            last_err = "bad_json"
            continue
        candidates = data.get("candidates") or []
        if not candidates:
            last_err = "no_candidate"
            continue
        parts = (((candidates[0] or {}).get("content") or {}).get("parts")) or []
        text = "".join(
            str(p.get("text") or "") for p in parts
            if isinstance(p, dict) and not p.get("thought")
        ).strip()
        if not text:
            last_err = "empty"
            continue
        return True, text
    return False, last_err


def _strip_fences(raw: str) -> str:
    t = (raw or "").strip()
    t = re.sub(r"^```(?:json)?\s*", "", t, flags=re.IGNORECASE)
    t = re.sub(r"\s*```$", "", t).strip()
    return t


def _valid_emotion(v, default="calm") -> str:
    e = str(v or "").strip().lower()
    return e if e in EMOTIONS else default


def _clean_ai_text(text: str) -> str:
    t = str(text or "").strip()
    t = t.replace("**", "").replace("__", "")
    t = re.sub(r"^\s*[\[\(]?\s*(?:서연|민준)\s*[\]\)]?\s*[:：]\s*", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t[:600]


def _parse_single_reply(raw: str):
    """JSON {"emotion","text"} 우선 파싱. JSON 이 아니면 원문을 답변으로 그대로 쓴다."""
    t = _strip_fences(raw)
    data = None
    try:
        data = json.loads(t)
    except Exception:
        m = re.search(r"\{.*\}", t, flags=re.DOTALL)
        if m:
            try:
                data = json.loads(m.group(0))
            except Exception:
                data = None
    if isinstance(data, dict):
        text = _clean_ai_text(data.get("text") or data.get("message") or data.get("reply") or "")
        if text:
            return text, _valid_emotion(data.get("emotion"))
    elif isinstance(data, list) and data and isinstance(data[0], dict):
        text = _clean_ai_text(data[0].get("text") or "")
        if text:
            return text, _valid_emotion(data[0].get("emotion"))
    text = _clean_ai_text(t)
    if not text:
        return "", "calm"
    return text, "calm"


def _parse_both_reply(raw: str, speaker_ids: list):
    """'함께' 모드 JSON 배열 파싱 → [{speaker,text,emotion,delay}, ...] 또는 None."""
    f_id, m_id = speaker_ids[0], speaker_ids[1]
    f_name, m_name = AVATARS[f_id]["name"], AVATARS[m_id]["name"]
    t = _strip_fences(raw)
    data = None
    try:
        data = json.loads(t)
    except Exception:
        m = re.search(r"(\[.*\]|\{.*\})", t, flags=re.DOTALL)
        if m:
            try:
                data = json.loads(m.group(1))
            except Exception:
                data = None

    items = []
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        if isinstance(data.get("replies"), list):
            items = data["replies"]
        else:
            items = [data]

    out = {}

    def who(item):
        raw_sp = item.get("speaker") or item.get("name") or item.get("id") or ""
        v = str(raw_sp).strip().lower()
        if v == f_id.lower() or f_name in str(raw_sp) or v in ("female", "f", f_name.lower(), "여자"):
            return f_id
        if v == m_id.lower() or m_name in str(raw_sp) or v in ("male", "m", m_name.lower(), "남자"):
            return m_id
        return ""

    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        sp = who(item)
        if sp in (f_id, m_id) and sp not in out:
            text = _clean_ai_text(item.get("text") or item.get("message") or item.get("reply") or "")
            if text:
                out[sp] = (text, _valid_emotion(item.get("emotion")))

    def result():
        return [
            {"speaker": f_id, "name": f_name, "text": out[f_id][0], "emotion": out[f_id][1],
             "audio": None, "delay": 550},
            {"speaker": m_id, "name": m_name, "text": out[m_id][0], "emotion": out[m_id][1],
             "audio": None, "delay": 800},
        ]

    if f_id in out and m_id in out:
        return result()

    # JSON 이 깨졌을 때: "서연: ... / 민준: ..." 줄 형식 시도
    if t:
        for line in re.split(r"\n+", t):
            for sp, nm in ((f_id, f_name), (m_id, m_name)):
                pat = r"^\s*[\[\(]?\s*(?:%s|%s)\s*[\]\)]?\s*[:：]\s*(.+)" % (
                    re.escape(nm), re.escape(sp))
                mm = re.match(pat, line, flags=re.IGNORECASE)
                if mm and sp not in out:
                    text = _clean_ai_text(mm.group(1))
                    if text:
                        out[sp] = (text, "calm")
    if f_id in out and m_id in out:
        return result()

    # 마지막 안전 폴백: JSON 기호를 걷어낸 글을 절반으로 나눠 배분
    if t:
        cleaned = re.sub(r"[{}\[\]\"]", " ", t)
        cleaned = re.sub(
            r"speaker|emotion|text|%s|%s|%s|%s" % (
                re.escape(f_id), re.escape(m_id), re.escape(f_name), re.escape(m_name)),
            " ", cleaned, flags=re.IGNORECASE,
        )
        for ew in EMOTIONS:
            cleaned = cleaned.replace(ew, " ")
        cleaned = re.sub(r"\s+", " ", cleaned).strip(" :,.")
        if len(cleaned) >= 24:
            mid = len(cleaned) // 2
            cut = cleaned.find(" ", mid)
            if cut == -1:
                cut = mid
            a, b = cleaned[:cut].strip(), cleaned[cut:].strip()
            if a and b:
                out[f_id] = (_clean_ai_text(a), "calm")
                out[m_id] = (_clean_ai_text(b), "calm")
                return result()
    return None


def build_ai_replies(mode: str, raw: str, speaker_ids: list):
    """Gemini 원문 응답 → replies 리스트. 파싱 실패 시 None(규칙 기반 폴백으로 넘김)."""
    if mode == "both" and len(speaker_ids) == 2:
        parsed = _parse_both_reply(raw, speaker_ids)
        if not parsed:
            return None
        return [
            make_reply(p["speaker"], p["text"], audio=None, topic="ai",
                       delay=p["delay"], emotion=p["emotion"])
            for p in parsed
        ]
    sp = speaker_ids[0]
    text, emo = _parse_single_reply(raw)
    if not text:
        return None
    return [make_reply(sp, text, audio=None, topic="ai", delay=550, emotion=emo)]


# ---------------------------------------------------------------------------
# 6. 라우트
# ---------------------------------------------------------------------------
@app.get("/api/load")
def api_load():
    avatars_out = {}
    for aid in AVATAR_ORDER:
        a = AVATARS[aid]
        avatars_out[aid] = {
            "id": a["id"],
            "name": a["name"],
            "gender": a["gender"],
            "medium": "photo",
            "role": a["role"],
            "tagline": a["tagline"],
            "age": a["age"],
            "color": a["color"],
            "pitch": a["pitch"],
            "rate": a["rate"],
            "greeting": a["greeting"],
            "greet_audio": a.get("greet_audio"),
            "image": a.get("image") or f"avatars/{aid}.jpg",
        }
    return jsonify(
        app="AI 아바타 토크",
        avatars=avatars_out,
        # 실사 인물 사진 20명 (여 10 / 남 10)
        female_ids=FEMALE_IDS,
        male_ids=MALE_IDS,
        modes=MODES,
        chips=CHIPS,
        defaults={
            "mode": "solo",
            "solo_id": DEFAULT_SOLO_ID,
            "female_id": DEFAULT_FEMALE_ID,
            "male_id": DEFAULT_MALE_ID,
            "voice_on": True,
        },
    )


@app.get("/api/status")
def api_status():
    """공개 서버 상태. 공개 모드에서는 connected=True, public_mode=True 로 알려 준다."""
    key, source = _resolve_key()
    return jsonify(
        connected=True if PUBLIC_MODE else bool(key),
        public_mode=bool(PUBLIC_MODE),
        ai_ready=bool(key),
        source=source if key else "none",
        daily_limit=_daily_limit(),
    )


@app.post("/api/set-key")
def api_set_key():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = {}
    key = str(data.get("api_key") or "").strip()

    if PUBLIC_MODE:
        cur_key, cur_source = _resolve_key()
        return jsonify(
            ok=False,
            connected=True,
            public_mode=True,
            source=cur_source if cur_key else "none",
            error="공개용 서버에서는 AI 키를 따로 넣지 않아도 바로 대화할 수 있어요.",
        )

    if not key:
        saved_ok = _write_saved_key("")
        cur_key, cur_source = _resolve_key()
        return jsonify(
            ok=saved_ok,
            connected=bool(cur_key),
            source=cur_source if cur_key else "none",
            message="저장된 키를 지웠어요." if saved_ok else "키 파일을 지우지 못했어요.",
        )

    if len(key) > 300 or any(c.isspace() for c in key):
        return jsonify(ok=False, error="키 형식이 올바르지 않아요. 공백 없이 한 줄로 붙여넣어 주세요.")

    valid, err = _validate_gemini_key(key)
    if not valid:
        return jsonify(ok=False, error=err or "API 키를 확인하지 못했어요.")
    if not _write_saved_key(key):
        return jsonify(ok=False, error="키를 저장하지 못했어요. 잠시 후 다시 시도해 주세요.")

    cur_key, cur_source = _resolve_key()
    return jsonify(
        ok=True,
        connected=bool(cur_key),
        source=cur_source if cur_key else "saved",
        message="연결되었습니다!",
    )


def _pick_speaker_ids(data: dict):
    """요청 body → (mode, [speaker_id, ...]).

    - solo: avatar_id (20명 중 아무나) / 예전 mode("seoyeon"|"minjun") 도 호환
    - both: female_id + male_id (성별이 맞지 않으면 기본값으로 보정)
    """
    mode_raw = data.get("mode")
    if mode_raw == "both":
        f = str(data.get("female_id") or data.get("avatar_id") or DEFAULT_FEMALE_ID)
        m = str(data.get("male_id") or DEFAULT_MALE_ID)
        if f not in AVATARS or AVATARS[f]["gender"] != "F":
            f = DEFAULT_FEMALE_ID
        if m not in AVATARS or AVATARS[m]["gender"] != "M":
            m = DEFAULT_MALE_ID
        return "both", [f, m]
    if mode_raw in ("seoyeon", "minjun"):
        aid = mode_raw
    else:
        aid = str(data.get("avatar_id") or DEFAULT_SOLO_ID)
    if aid not in AVATARS:
        aid = DEFAULT_SOLO_ID
    return "solo", [aid]


# ---------------------------------------------------------------------------
# 6-1. 일일 대화 횟수 제한 (IP · 날짜별, SQLite + 메모리 폴백)
# ---------------------------------------------------------------------------
_MEM_LOCK = threading.Lock()
_MEM_COUNTS: dict = {}
_KST = timezone(timedelta(hours=9))


def _daily_limit() -> int:
    try:
        v = int((os.environ.get("DAILY_CHAT_LIMIT") or "60").strip())
        return max(1, v)
    except Exception:
        return 60


def _client_ip() -> str:
    xff = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    if xff:
        return xff[:64]
    return (request.remote_addr or "unknown").strip()[:64] or "unknown"


def _today_kst() -> str:
    return datetime.now(_KST).strftime("%Y-%m-%d")


def _usage_db_path() -> str:
    return os.path.join(_data_dir(), "chat_usage.sqlite3")


def _check_and_count_chat(ip: str):
    """(allowed, used, limit) — 허용되면 카운트를 1 올린다."""
    limit = _daily_limit()
    day = _today_kst()
    try:
        conn = sqlite3.connect(_usage_db_path(), timeout=5)
        try:
            with conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS chat_usage ("
                    "day TEXT NOT NULL, ip TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 0, "
                    "PRIMARY KEY (day, ip))"
                )
                row = conn.execute(
                    "SELECT count FROM chat_usage WHERE day=? AND ip=?", (day, ip)
                ).fetchone()
                used = int(row[0]) if row else 0
                if used >= limit:
                    return False, used, limit
                conn.execute(
                    "INSERT INTO chat_usage(day, ip, count) VALUES(?,?,1) "
                    "ON CONFLICT(day, ip) DO UPDATE SET count = count + 1",
                    (day, ip),
                )
                used += 1
        finally:
            conn.close()
        return True, used, limit
    except Exception:
        # SQLite 를 쓸 수 없는 환경: 메모리 카운터로 대체
        with _MEM_LOCK:
            key = (day, ip)
            used = int(_MEM_COUNTS.get(key, 0))
            if used >= limit:
                return False, used, limit
            used += 1
            _MEM_COUNTS[key] = used
            return True, used, limit


def _limit_replies(mode: str, speaker_ids: list, limit: int) -> list:
    """일일 한도를 다 썼을 때 친절하게 안내하는 말풍선(429 대신 normal 응답)."""
    text = (
        f"오늘은 저희와 {limit}번 이야기를 다 나눴어요. "
        "정말 재미있었는데 죄송해요! 내일 다시 찾아 주시면 더 많이 이야기해요. "
        "오늘 하루도 수고 많으셨어요."
    )
    if mode == "both" and len(speaker_ids) == 2:
        f_id, m_id = speaker_ids[0], speaker_ids[1]
        f_text = (
            f"아이고, 오늘 {limit}번 대화를 다 썼네요. "
            "그동안 이야기해 주셔서 정말 고마웠어요! 내일 다시 만나요."
        )
        m_text = "네, 오늘은 여기까지죠. 내일 다시 편하게 이야기 나눠요. 수고 많으셨어요."
        return [
            make_reply(f_id, f_text, audio=None, topic="limit", delay=500, emotion="empathy"),
            make_reply(m_id, m_text, audio=None, topic="limit", delay=750, emotion="empathy"),
        ]
    sp = speaker_ids[0]
    return [make_reply(sp, text, audio=None, topic="limit", delay=500, emotion="empathy")]


@app.post("/api/chat")
def api_chat():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = {}
    message = str(data.get("message") or "").strip()[:400]
    history = data.get("history")
    if not isinstance(history, list):
        history = []
    # 히스토리는 최근 40개만, dict 항목만 남긴다
    clean_history = [h for h in history[-40:] if isinstance(h, dict)]

    if not message:
        return jsonify(replies=[], error="empty_message")

    mode, speaker_ids = _pick_speaker_ids(data)

    # 일일 횟수 제한 (IP 기준 · 날짜별). 초과해도 429 대신 자연스러운 안내 말풍선으로 답한다.
    allowed, used, limit = _check_and_count_chat(_client_ip())
    if not allowed:
        out = {"ok": True, "replies": _limit_replies(mode, speaker_ids, limit), "topic": "limit",
               "mode": mode, "ai": False, "needs_key": False, "limit_reached": True,
               "used": used, "daily_limit": limit, "remaining": 0}
        if mode == "solo":
            out["avatar_id"] = speaker_ids[0]
        else:
            out["female_id"], out["male_id"] = speaker_ids
        return jsonify(out)

    body_key = "" if PUBLIC_MODE else str(data.get("api_key") or "").strip()
    api_key, _source = _resolve_key(body_key)

    ai_replies = None
    if api_key:
        ok, raw = _gemini_generate(api_key, mode, message, clean_history, speaker_ids)
        if ok:
            ai_replies = build_ai_replies(mode, raw, speaker_ids)

    if ai_replies:
        replies = ai_replies
        norm = norm_text(message)
        topic = detect_chip(norm) or "chat"
        for r in replies:
            r["topic"] = topic
        ai_used = True
    else:
        replies = generate_replies(message, mode, clean_history, speaker_ids)
        topic = replies[0]["topic"] if replies else "chat"
        ai_used = False

    # 실시간 서버 음성: 각 답변을 병렬 합성해 audio_data 로 붙인다(실패하면 None → 프런트 폴백)
    attach_audio_data(replies)

    out = {
        "ok": True,
        "replies": replies,
        "topic": topic,
        "mode": mode,
        "ai": ai_used,
        # 공개 모드에서는 키 안내를 띄우지 않는다(서버 키로 동작하거나 규칙 대본으로 폴백)
        "needs_key": (not bool(api_key)) and (not PUBLIC_MODE),
        "used": used,
        "daily_limit": limit,
        "remaining": max(0, limit - used),
    }
    if mode == "solo":
        out["avatar_id"] = speaker_ids[0]
    else:
        out["female_id"], out["male_id"] = speaker_ids
    return jsonify(out)


@app.post("/api/tts")
def api_tts():
    """{"text": "...", "avatar_id": "..."} → edge_tts MP3 data URL.

    첫 인사 다시 듣기·말풍선 다시 듣기 등에서 사용. 실패해도 200 + ok=False.
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = {}
    text = str(data.get("text") or "").strip()[:400]
    avatar = str(data.get("avatar_id") or data.get("speaker") or DEFAULT_SOLO_ID)
    if avatar not in AVATARS:
        avatar = DEFAULT_SOLO_ID
    if not text:
        return jsonify(ok=False, audio_data=None, avatar_id=avatar, error="empty_text")
    api_key, _ = _resolve_key("" if PUBLIC_MODE else str(data.get("api_key") or ""))
    audio, source = synthesize_mp3_data_url(text, avatar, api_key=api_key)
    if not audio:
        return jsonify(ok=False, audio_data=None, avatar_id=avatar, error="tts_failed")
    gender = (AVATARS.get(avatar) or {}).get("gender", "F")
    return jsonify(ok=True, audio_data=audio, avatar_id=avatar, tts_source=source, gender=gender)


# ---------------------------------------------------------------------------
# 7. 공개 웹앱 라우트 — index.html(동적 OG 태그) · 매니페스트 · 서비스워커
# ---------------------------------------------------------------------------
@app.get("/")
def index_page():
    """index.html 을 서빙하되 OG 미리보기용 절대 주소({{SITE_URL}})를 요청 호스트로 채운다."""
    try:
        with open(os.path.join(BASE_DIR, "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
    except Exception:
        return Response("index.html not found", status=500, mimetype="text/plain")
    base = (os.environ.get("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if not base:
        base = request.url_root.rstrip("/")
    html = html.replace("{{SITE_URL}}", base)
    resp = Response(html, content_type="text/html; charset=utf-8")
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.get("/healthz")
def healthz():
    return jsonify(ok=True, app="AI 아바타 토크")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT") or 5050), debug=False)
