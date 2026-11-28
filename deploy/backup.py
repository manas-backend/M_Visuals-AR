import os, shutil, datetime
import boto3
from dotenv import load_dotenv

load_dotenv()

db_path = os.path.join("data", "webar.db")
if not os.path.exists(db_path):
    print("XATO: data/webar.db fayli topilmadi!")
    exit(1)

stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
tmp_copy = f"backup_{stamp}.db"
shutil.copy2(db_path, tmp_copy)

s3 = boto3.client(
    "s3",
    endpoint_url=os.getenv("R2_ENDPOINT"),
    aws_access_key_id=os.getenv("R2_ACCESS_KEY_ID"),
    aws_secret_access_key=os.getenv("R2_SECRET_ACCESS_KEY"),
)

key = f"backups/{tmp_copy}"
s3.upload_file(tmp_copy, os.getenv("R2_BUCKET"), key)
os.remove(tmp_copy)
print(f"MUVAFFAQIYATLI: {db_path} -> R2 ({key}) ga yuklandi!")
