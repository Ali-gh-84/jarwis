from gtts import gTTS
from pygame import mixer
import tempfile
import os
import time

mixer.init()

text = "سلام چه کاری میتونم برای شما انجام دهم؟"

with tempfile.NamedTemporaryFile(delete=False, suffix='.mp3') as tmpfile:
    temp_filename = tmpfile.name

# استفاده از 'ar' به جای 'fa'
tts = gTTS(text=text, lang='ar', slow=False)
tts.save(temp_filename)

mixer.music.load(temp_filename)
mixer.music.play()

while mixer.music.get_busy():
    time.sleep(0.1)

os.unlink(temp_filename)
print("✅ صدا پخش شد!")