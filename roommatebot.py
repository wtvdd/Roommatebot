import discord
from discord.ext import commands
import requests
import datetime
import json
import hashlib
import gspread
import os
from oauth2client.service_account import ServiceAccountCredentials
from google import genai
from google.genai import types
from io import BytesIO
from PIL import Image

# --- SECURITY CONFIGURATION ---
# Load keys safely from config.json so they aren't exposed on GitHub
if not os.path.exists("config.json"):
    print("❌ ERROR: config.json not found! Please create it with your API keys.")
    exit()

with open("config.json", "r") as f:
    config = json.load(f)

DISCORD_TOKEN = config["DISCORD_TOKEN"]
GOOGLE_API_KEY = config["GOOGLE_API_KEY"]

SHEET_NAME = "HouseFinances"  
CREDENTIALS_FILE = "credentials.json" 

# Configure Google AI Client
client = genai.Client(api_key=GOOGLE_API_KEY)

# --- BOT SETUP ---
intents = discord.Intents.default()
intents.message_content = True 
bot = commands.Bot(command_prefix='!', intents=intents)

# --- GOOGLE SHEETS CONNECTION ---
def get_db():
    scope = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
    creds = ServiceAccountCredentials.from_json_keyfile_name(CREDENTIALS_FILE, scope)
    client = gspread.authorize(creds)
    sheet = client.open(SHEET_NAME)
    return sheet

# --- SMART RECEIPT SCANNER ---
def parse_receipt(image_url):
    print(f"\n--- STARTING SMART SCAN ---")
    try:
        response = requests.get(image_url)
        if response.status_code != 200: return None, "Failed to download", None
            
        image_bytes = response.content
        image_hash = hashlib.sha256(image_bytes).hexdigest()
        
        try:
            img = Image.open(BytesIO(image_bytes))
            if img.mode in ("RGBA", "P"): img = img.convert("RGB")
        except Exception as e: return None, f"Image Error: {e}", None

        prompt = """
        Analyze this receipt. 
        1. Extract the Merchant Name.
        2. Extract the Grand Total.
        3. List every item and infer if it is TAXABLE in Quebec/Canada.
           - Rule: Basic Groceries (Milk, Bread, Veggies, Meat) = false.
           - Rule: Alcohol, Snacks, Junk Food, Hot Food, Hygiene, Home Goods = true.

        Return ONLY valid JSON:
        {
          "merchant": "Store Name",
          "items": [
            {"name": "Item Name", "price": 0.00, "is_taxed": true}
          ],
          "total": 0.00
        }
        """

        print("DEBUG: Sending to Gemini 2.5...")
        response = client.models.generate_content(
            model='gemini-2.5-flash',
            contents=[prompt, img],
            config=types.GenerateContentConfig(response_mime_type="application/json")
        )
        data = json.loads(response.text)
        return data, None, image_hash

    except Exception as e:
        print(f"Error scanning receipt: {e}")
        return None, str(e), None

# --- EVENTS ---
@bot.event
async def on_ready():
    print(f'✅ Logged in as {bot.user}')

# --- COMMANDS ---
@bot.command()
async def scan(ctx):
    if not ctx.message.attachments:
        await ctx.send("❌ Please attach a receipt!")
        return
    
    await ctx.send("👀 **Scanning... (Connecting to Cloud)**")
    data, error, img_hash = parse_receipt(ctx.message.attachments[0].url)
    
    if error:
        await ctx.send(f"❌ Error: {error}")
        return

    sheet = get_db()
    ws = sheet.worksheet("Expenses")
    records = ws.get_all_records()
    
    for r in records:
        if str(r.get('ImageHash')) == str(img_hash):
            await ctx.send(f"🛑 **Duplicate!** Receipt #{r['ID']} already uploaded.")
            return

    new_id = len(records) + 1
    merchant = data.get('merchant', 'Unknown')
    total = data.get('total', 0.0)
    items_json = json.dumps(data.get('items', []))
    date = datetime.date.today().isoformat()
    
    ws.append_row([new_id, date, ctx.author.name, merchant, total, "ALL", items_json, img_hash])
    
    embed = discord.Embed(title=f"🧾 Receipt #{new_id} Saved: {merchant}", color=0x00ff00)
    embed.add_field(name="Total", value=f"**${total:.2f}**", inline=False)
    embed.set_footer(text="Saved to Google Sheets.")
    await ctx.send(embed=embed)

@bot.command()
async def split(ctx, receipt_id: int):
    mentions = ctx.message.mentions
    if not mentions:
        await ctx.send("❌ Tag users: `!split 12 @Nick`")
        return

    split_names = [u.name for u in mentions]
    if ctx.author.name not in split_names: split_names.append(ctx.author.name)
    split_json = json.dumps(split_names)

    sheet = get_db()
    ws = sheet.worksheet("Expenses")
    
    cell = ws.find(str(receipt_id), in_column=1)
    if not cell:
        await ctx.send("Receipt not found.")
        return
        
    ws.update_cell(cell.row, 6, split_json)
    await ctx.send(f"🔀 **Updated:** Receipt #{receipt_id} shared by: **{', '.join(split_names)}**")

@bot.command()
async def breakdown(ctx, receipt_id: int):
    sheet = get_db()
    ws = sheet.worksheet("Expenses")
    
    records = ws.get_all_records()
    row = next((r for r in records if str(r['ID']) == str(receipt_id)), None)
    
    if not row:
        await ctx.send("Receipt not found.")
        return

    items_str = row['ItemsJSON']
    items = json.loads(items_str) if items_str else []

    list_text = ""
    for idx, item in enumerate(items, 1):
        icon = "🍺" if item.get('is_taxed') else "🥦"
        name_display = f"~~{item['name']}~~" if item['price'] == 0 else item['name']
        list_text += f"**{idx}.** {icon} {name_display} — ${item['price']:.2f}\n"
    
    embed = discord.Embed(title=f"🛒 #{receipt_id} {row['Description']}", description=list_text or "No items.", color=0x3498db)
    await ctx.send(embed=embed)

@bot.command()
async def exclude(ctx, receipt_id: int, item_index: int):
    sheet = get_db()
    ws = sheet.worksheet("Expenses")
    
    cell = ws.find(str(receipt_id), in_column=1)
    if not cell: return

    row_values = ws.row_values(cell.row)
    current_total = float(row_values[4]) 
    items_json = row_values[6]
    
    items = json.loads(items_json)
    if item_index < 1 or item_index > len(items): return

    item = items[item_index-1]
    if item['price'] == 0: return

    tax_rate = 0.14975 if item.get('is_taxed') else 0.0
    deduction = item['price'] * (1 + tax_rate)
    new_total = current_total - deduction
    
    items[item_index-1]['price'] = 0
    items[item_index-1]['name'] += " (Excluded)"
    
    ws.update_cell(cell.row, 5, new_total) 
    ws.update_cell(cell.row, 7, json.dumps(items)) 
    
    await ctx.send(f"🗑️ **Receipt #{receipt_id}:** Removed **{item['name']}**. New Total: **${new_total:.2f}**")

@bot.command()
async def paid(ctx, amount: float, receiver: discord.Member):
    sheet = get_db()
    ws = sheet.worksheet("Payments")
    date = datetime.date.today().isoformat()
    ws.append_row([date, ctx.author.name, receiver.name, amount])
    await ctx.send(f"💸 **{ctx.author.name}** paid **{receiver.name}** ${amount:.2f}.")

@bot.command()
async def add(ctx, amount: float, *, description: str):
    sheet = get_db()
    ws = sheet.worksheet("Expenses")
    new_id = len(ws.col_values(1)) 
    date = datetime.date.today().isoformat()
    
    ws.append_row([new_id, date, ctx.author.name, description, amount, "ALL", "", "MANUAL"])
    await ctx.send(f"✅ Added **${amount:.2f}** for {description}.")

# --- TRICOUNT MATH (SHEETS VERSION) ---
@bot.command()
async def balance(ctx):
    await ctx.send("🧮 **Calculating... (This may take a moment)**")
    sheet = get_db()
    
    expenses = sheet.worksheet("Expenses").get_all_records()
    payments = sheet.worksheet("Payments").get_all_records()
    
    users = set()
    for r in expenses:
        users.add(r['User'])
        if r['SplitWith'] and r['SplitWith'] != "ALL":
            try: 
                for u in json.loads(r['SplitWith']): users.add(u)
            except: pass
            
    for p in payments:
        users.add(p['Payer'])
        users.add(p['Receiver'])
        
    all_users = list(users)
    if not all_users:
        await ctx.send("No history found.")
        return

    balances = {u: 0.0 for u in all_users}

    for r in expenses:
        payer = r['User']
        amount = float(r['Amount'])
        split_json = r['SplitWith']
        
        group = []
        if not split_json or split_json == "ALL": group = all_users
        else:
            try: group = json.loads(split_json)
            except: group = all_users
            
        group = [g for g in group if g in balances]
        if not group: group = all_users
        
        cost_per_person = amount / len(group)
        
        if payer in balances: balances[payer] += amount
        for person in group: balances[person] -= cost_per_person

    for p in payments:
        payer = p['Payer']
        receiver = p['Receiver']
        amount = float(p['Amount'])
        
        if payer in balances: balances[payer] += amount
        if receiver in balances: balances[receiver] -= amount

    debtors = []
    creditors = []
    for user, amount in balances.items():
        if amount < -0.01: debtors.append({'user': user, 'amount': amount})
        elif amount > 0.01: creditors.append({'user': user, 'amount': amount})
        
    debtors.sort(key=lambda x: x['amount'])
    creditors.sort(key=lambda x: x['amount'], reverse=True)

    settlements = []
    while debtors and creditors:
        debtor = debtors[0]
        creditor = creditors[0]
        amount = min(abs(debtor['amount']), creditor['amount'])
        
        if amount > 0.01:
            settlements.append(f"💸 **{debtor['user']}** pays **{creditor['user']}** ${amount:.2f}")
        
        debtor['amount'] += amount
        creditor['amount'] -= amount
        if abs(debtor['amount']) < 0.01: debtors.pop(0)
        if creditor['amount'] < 0.01: creditors.pop(0)

    embed = discord.Embed(title="🏠 House Finances (Google Sheets)", color=0x00ff00)
    net_text = ""
    for user, val in balances.items():
        if val > 0.01: net_text += f"🟢 **{user}** is owed ${val:.2f}\n"
        elif val < -0.01: net_text += f"🔴 **{user}** owes ${abs(val):.2f}\n"
        else: net_text += f"⚪ **{user}** is square\n"
        
    embed.add_field(name="📊 Net Positions", value=net_text, inline=False)
    embed.add_field(name="👉 Payment Plan", value="\n".join(settlements) or "All square.", inline=False)
    embed.set_footer(text="Data source: Google Sheets")
    
    await ctx.send(embed=embed)

@bot.command()
async def audit(ctx):
    sheet = get_db()
    expenses = sheet.worksheet("Expenses").get_all_records()[-10:] 
    
    text = ""
    for r in expenses:
        split_display = "Everyone"
        if r['SplitWith'] != "ALL":
             try: split_display = ", ".join(json.loads(r['SplitWith']))
             except: pass
             
        text += f"**#{r['ID']}** `{r['Date']}` **{r['Description']}**\n"
        text += f" > 💰 ${r['Amount']} by **{r['User']}**\n"
        text += f" > 👥 Split: {split_display}\n\n"
        
    embed = discord.Embed(title="🔍 Audit (Last 10)", description=text or "Empty", color=0xF1C40F)
    await ctx.send(embed=embed)

bot.run(DISCORD_TOKEN)