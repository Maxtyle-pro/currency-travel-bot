import requests
from dotenv import load_dotenv
import os
load_dotenv()

def get_current_rate(default: str = "USD", currencies :list[str] = ["EUR", "GBP", "JPY"]):
    url = "https://api.exchangerate.host/live"
    params = {
        "access_key": os.getenv("CURRENCY_ACCESS_KEY"),
        "success": default,
        "currencies": ",".join(currencies)
    }
    response = requests.get(url, params=params)
    if response.status_code == 200:
        data = response.json()
        return data
    else:
        return f"Error: {response.status_code}"

def convert_currency(amount: float, from_currency: str, to_currency: str):
    url = "http://api.exchangerate.host/convert"
    params = {
        "access_key": os.getenv("CURRENCY_ACCESS_KEY"),
        "from": from_currency,
        "to": to_currency,
        "amount": amount
    }
    response = requests.get(url, params=params)
    if response.status_code == 200:
        data = response.json()
        return data
    else:
        return f"Error: {response.status_code}"

def get_all_supported_currencies():
    url = "https://api.exchangerate.host/list"
    params = {
        "access_key": os.getenv("ACCESS_KEY"),
    }
    response = requests.get(url, params=params)
    if response.status_code == 200:
        data = response.json()
        return data
    else:
        return f"Error: {response.status_code}"

if __name__ == "__main__":
    print(get_all_supported_currencies())  