# Cheeeezzk Discord Bot V1.3  

쿠키를 사용해 네이버계정 로그인을 하면 현재 팔로우중인 스트리머의 방송 시작, 방제 및 카테고리 변경, 방송 종료 알림을 보내주는 디스코드 봇입니다.

명령어:  
/도움말  
/로그인 <NID_AUT> <NID_SES>  
/로그아웃  
/채널설정  
/정보  
<자세한 설명은 /도움말 사용해주세요>

**코드의 90%이상은 ChatGPT 및 Claude가 작성**했으며, 오류 발생시 Issue작성 부탁드립니다.

## 업데이트 로그

V1.3: 명령어 한글화, 커뮤니티 알림 기능과 다시보기 관련 편의 기능 추가  
V1.2: 콘솔 로그 강화 및 json,api 안정성 추가, 알림설정이 되어있는 스트리머만 알림이 보내지는 기능 추가  
V1.1: /help 및 /logout추가, 방송종료 임베드 추가, 방송 정보 변경에 태그 변경 추가 및 임베드 하나로 묶음, 명령어 설명 개선, 상태 저장 로직 개선  
V1.0: 기능적인 부분 완성

## 주의사항

초보 개발자 입니다. 코딩을 조금 하신분이 제 코드를 보시면 화가 많이 나실 수도 있으니 양해 부탁드립니다.

**[스트리밍 알림 BOT](https://streaming-bot.czzk.kr) 및 [푸딩][def]을 다소 참고**하였으며,  
문제시 레포지토리 비공개 처리토록 하겠습니다.

**봇 하나당 서버 하나의 단일 서버만을 고려하고 개발**되었으며,  
봇 하나에 여러개의 서버 사용시에 발생되는 일들은 책임지지 않습니다.

**로그인, 로그아웃, 채널 설정, 정보 명령은 BOT_OWNER_ID에 지정된 봇 소유자만 사용할 수 있습니다.**  
BOT_OWNER_ID가 설정되지 않으면 해당 명령은 누구에게도 허용되지 않습니다.

**네이버 쿠키는 Fernet으로 암호화해 config.json에 저장**되며, 암호화 키는 .env의 COOKIE_ENCRYPTION_KEY에서 읽습니다.  
.env와 config.json은 Git에서 제외됩니다. 암호화 키를 잃으면 저장된 쿠키를 복구할 수 없습니다.

### 첫 실행 설정

1. .env.example을 복사해 .env를 만들고 DISCORD_TOKEN 및 봇 소유자의 Discord 사용자 ID를 입력합니다.
2. 암호화 키를 생성해 .env에 넣습니다: `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`
3. 기존 config.json에 평문 쿠키가 있으면, COOKIE_ENCRYPTION_KEY를 설정한 뒤 봇을 시작해 한 번 암호화 이전을 완료합니다.
4. 봇 소유자가 /로그인과 /채널설정을 실행합니다.

**Cheeeezzk Discord Bot는 치지직 비공식api를 사용**하며,  
임의로 CHECK_INTERVAL(default:60)을 줄여서 발생되는 일들은 책임지지 않습니다.  
**공식api에서 현재 팔로우중인 목록을 불러오는 기능은 없으므로,** 비공식api의 사용이 불가피함을 알립니다.

Cheeeezzk Discord Bot은 치지직 또는 네이버에서 운영하지 않습니다.

[def]: https://ddockson.notion.site/60e24ce5dee549faaee5bc7f4084efae
