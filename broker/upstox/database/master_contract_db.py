# database/master_contract_db.py

import gzip
import os
import shutil

import pandas as pd
import requests
from sqlalchemy import Column, Float, Index, Integer, Sequence, String
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import scoped_session, sessionmaker

from database.engine_factory import create_db_engine
from extensions import socketio  # Import SocketIO
from utils.logging import get_logger

logger = get_logger(__name__)


DATABASE_URL = os.getenv("DATABASE_URL")  # Replace with your database path

engine = create_db_engine(DATABASE_URL)
db_session = scoped_session(sessionmaker(autocommit=False, autoflush=False, bind=engine))
Base = declarative_base()
Base.query = db_session.query_property()


class SymToken(Base):
    __tablename__ = "symtoken"
    id = Column(Integer, Sequence("symtoken_id_seq"), primary_key=True)
    symbol = Column(String, nullable=False, index=True)  # Single column index
    brsymbol = Column(String, nullable=False, index=True)  # Single column index
    name = Column(String)
    exchange = Column(String, index=True)  # Include this column in a composite index
    brexchange = Column(String, index=True)
    token = Column(String, index=True)  # Indexed for performance
    expiry = Column(String)
    strike = Column(Float)
    lotsize = Column(Integer)
    instrumenttype = Column(String)
    tick_size = Column(Float)

    # Define a composite index on symbol and exchange columns
    __table_args__ = (Index("idx_symbol_exchange", "symbol", "exchange"),)


def init_db():
    logger.info("Initializing Master Contract DB")
    Base.metadata.create_all(bind=engine)


def delete_symtoken_table():
    logger.info("Deleting Symtoken Table")
    SymToken.query.delete()
    db_session.commit()


def copy_from_dataframe(df):
    logger.info("Performing Bulk Insert")
    # Convert DataFrame to a list of dictionaries
    data_dict = df.to_dict(orient="records")

    # Retrieve existing tokens to filter them out from the insert
    existing_tokens = {result.token for result in db_session.query(SymToken.token).all()}

    # Filter out data_dict entries with tokens that already exist
    filtered_data_dict = [row for row in data_dict if row["token"] not in existing_tokens]

    # Insert in bulk the filtered records
    try:
        if filtered_data_dict:  # Proceed only if there's anything to insert
            db_session.bulk_insert_mappings(SymToken, filtered_data_dict)
            db_session.commit()
            logger.info(
                f"Bulk insert completed successfully with {len(filtered_data_dict)} new records."
            )
        else:
            logger.info("No new records to insert.")
    except Exception as e:
        logger.error(f"Error during bulk insert: {e}")
        db_session.rollback()


def download_and_unzip_upstox_data(url, input_path, output_path):
    """
    Downloads the compressed JSON from Upstox, unzips it, and saves it to the specified path.
    """
    logger.info("Downloading Upstox Master Contract")
    response = requests.get(url, timeout=(10, 120), stream=True)
    response.raise_for_status()
    with open(input_path, "wb") as f:
        for chunk in response.iter_content(chunk_size=1024 * 1024):
            if chunk:
                f.write(chunk)
    response.close()
    logger.info("Decompressing the JSON file")
    with gzip.open(input_path, "rb") as f_in:
        with open(output_path, "wb") as f_out:
            shutil.copyfileobj(f_in, f_out)


def reformat_symbol(row):
    symbol = row["symbol"]
    instrument_type = row["instrumenttype"]

    if instrument_type == "FUT":
        # For FUT, remove the spaces and append 'FUT' at the end
        parts = symbol.split(" ")
        if len(parts) == 5:  # Make sure the symbol has the correct format
            symbol = parts[0] + parts[2] + parts[3] + parts[4] + parts[1]
    elif instrument_type in ["CE", "PE"]:
        # For CE/PE, rearrange the parts and remove spaces
        parts = symbol.split(" ")
        if len(parts) == 6:  # Make sure the symbol has the correct format
            symbol = parts[0] + parts[3] + parts[4] + parts[5] + parts[1] + parts[2]
    else:
        symbol = symbol  # No change for other instrument types

    return symbol


def process_upstox_dataframe(df):
    """Transform one bounded batch of raw Upstox instrument records."""
    # Filter out NSE_COM instruments, matching the previous importer.
    df = df[df["segment"] != "NSE_COM"].copy()
    if df.empty:
        return pd.DataFrame(columns=[
            "token", "symbol", "name", "expiry", "strike", "lotsize",
            "instrumenttype", "exchange", "tick_size", "brsymbol", "brexchange",
        ])

    # return df

    # Assume your JSON structure requires some transformations to match your schema
    # For the sake of this example, let's assume 'df' now represents your transformed DataFrame
    # Map exchange names
    exchange_map = {
        "NSE_EQ": "NSE",
        "NSE_FO": "NFO",
        "NCD_FO": "CDS",
        "NSE_INDEX": "NSE_INDEX",
        "BSE_INDEX": "BSE_INDEX",
        "BSE_EQ": "BSE",
        "BSE_FO": "BFO",
        "BCD_FO": "BCD",
        "MCX_FO": "MCX",
        # Upstox quote-only world feeds — folded into OpenAlgo's GLOBAL_INDEX
        # bucket (mirrors Zerodha). Without this, these rows would silently
        # land with exchange=NULL after the .map() call.
        "GLOBAL_INDEX": "GLOBAL_INDEX",
        "GLOBAL_INDICATOR": "GLOBAL_INDEX",
    }
    segment_copy = df["segment"].copy()
    df["segment"] = df["segment"].map(exchange_map)
    df["expiry"] = pd.to_datetime(df["expiry"], unit="ms").dt.strftime("%d-%b-%y").str.upper()

    df = df[
        [
            "instrument_key",
            "trading_symbol",
            "name",
            "expiry",
            "strike_price",
            "lot_size",
            "instrument_type",
            "segment",
            "tick_size",
        ]
    ].rename(
        columns={
            "instrument_key": "token",
            "trading_symbol": "symbol",
            "name": "name",
            "expiry": "expiry",
            "strike_price": "strike",
            "lot_size": "lotsize",
            "instrument_type": "instrumenttype",
            "segment": "exchange",
            "tick_size": "tick_size",
        }
    )

    df["brsymbol"] = df["symbol"]
    df["symbol"] = df.apply(reformat_symbol, axis=1)
    df["brexchange"] = segment_copy

    # NSE Index Symbol Mapping (Upstox trading_symbol → OpenAlgo format)
    df["symbol"] = df["symbol"].replace({
        # Major NSE Indices
        "NIFTY 50": "NIFTY",
        "NIFTY NEXT 50": "NIFTYNXT50",
        "NIFTY FIN SERVICE": "FINNIFTY",
        "NIFTY BANK": "BANKNIFTY",
        "NIFTY MID SELECT": "MIDCPNIFTY",
        "INDIA VIX": "INDIAVIX",
        "HANGSENG BEES NAV": "HANGSENGBEESNAV",
        # Broad Market Indices
        "NIFTY 100": "NIFTY100",
        "NIFTY 200": "NIFTY200",
        "NIFTY 500": "NIFTY500",
        # Sectoral Indices
        "NIFTY ALPHA 50": "NIFTYALPHA50",
        "NIFTY AUTO": "NIFTYAUTO",
        "NIFTY COMMODITIES": "NIFTYCOMMODITIES",
        "NIFTY CONSUMPTION": "NIFTYCONSUMPTION",
        "NIFTY CPSE": "NIFTYCPSE",
        "NIFTY DIV OPPS 50": "NIFTYDIVOPPS50",
        "NIFTY ENERGY": "NIFTYENERGY",
        "NIFTY FMCG": "NIFTYFMCG",
        "NIFTY GROWSECT 15": "NIFTYGROWSECT15",
        "NIFTY INFRA": "NIFTYINFRA",
        "NIFTY IT": "NIFTYIT",
        "NIFTY MEDIA": "NIFTYMEDIA",
        "NIFTY METAL": "NIFTYMETAL",
        "NIFTY MNC": "NIFTYMNC",
        "NIFTY PHARMA": "NIFTYPHARMA",
        "NIFTY PSE": "NIFTYPSE",
        "NIFTY PSU BANK": "NIFTYPSUBANK",
        "NIFTY PVT BANK": "NIFTYPVTBANK",
        "NIFTY REALTY": "NIFTYREALTY",
        "NIFTY SERV SECTOR": "NIFTYSERVSECTOR",
        # Market Cap Indices
        "NIFTY MID LIQ 15": "NIFTYMIDLIQ15",
        "NIFTY MIDCAP 50": "NIFTYMIDCAP50",
        "NIFTY MIDCAP 100": "NIFTYMIDCAP100",
        "NIFTY MIDCAP 150": "NIFTYMIDCAP150",
        "NIFTY MIDSML 400": "NIFTYMIDSML400",
        "NIFTY SMLCAP 50": "NIFTYSMLCAP50",
        "NIFTY SMLCAP 100": "NIFTYSMLCAP100",
        "NIFTY SMLCAP 250": "NIFTYSMLCAP250",
        # Strategy Indices
        "NIFTY100 EQL WGT": "NIFTY100EQLWGT",
        "NIFTY100 LIQ 15": "NIFTY100LIQ15",
        "NIFTY100 LOWVOL30": "NIFTY100LOWVOL30",
        "NIFTY100 QUALTY30": "NIFTY100QUALTY30",
        "NIFTY200 QUALTY30": "NIFTY200QUALTY30",
        "NIFTY50 DIV POINT": "NIFTY50DIVPOINT",
        "NIFTY50 EQL WGT": "NIFTY50EQLWGT",
        "NIFTY50 PR 1X INV": "NIFTY50PR1XINV",
        "NIFTY50 PR 2X LEV": "NIFTY50PR2XLEV",
        "NIFTY50 TR 1X INV": "NIFTY50TR1XINV",
        "NIFTY50 TR 2X LEV": "NIFTY50TR2XLEV",
        "NIFTY50 VALUE 20": "NIFTY50VALUE20",
        # Government Securities Indices
        "NIFTY GS 10YR": "NIFTYGS10YR",
        "NIFTY GS 10YR CLN": "NIFTYGS10YRCLN",
        "NIFTY GS 11 15YR": "NIFTYGS1115YR",
        "NIFTY GS 15YRPLUS": "NIFTYGS15YRPLUS",
        "NIFTY GS 4 8YR": "NIFTYGS48YR",
        "NIFTY GS 8 13YR": "NIFTYGS813YR",
        "NIFTY GS COMPSITE": "NIFTYGSCOMPSITE",
    })

    # BSE Index Symbol Mapping (applied only to BSE_INDEX rows to avoid
    # conflicts with equity symbols that may share short names like AUTO, METAL)
    bse_idx_mask = df["exchange"] == "BSE_INDEX"
    df.loc[bse_idx_mask, "symbol"] = df.loc[bse_idx_mask, "symbol"].replace({
        "SNSX50": "SENSEX50",
        "SNXT50": "BSESENSEXNEXT50",
        "MID150": "BSE150MIDCAPINDEX",
        "LMI250": "BSE250LARGEMIDCAPINDEX",
        "MSL400": "BSE400MIDSMALLCAPINDEX",
        "AUTO": "BSEAUTO",
        "BSE CG": "BSECAPITALGOODS",
        "CARBON": "BSECARBONEX",
        "BSE CD": "BSECONSUMERDURABLES",
        "CPSE": "BSECPSE",
        "DOL100": "BSEDOLLEX100",
        "DOL200": "BSEDOLLEX200",
        "DOL30": "BSEDOLLEX30",
        "ENERGY": "BSEENERGY",
        "BSEFMC": "BSEFASTMOVINGCONSUMERGOODS",
        "FINSER": "BSEFINANCIALSERVICES",
        "GREENX": "BSEGREENEX",
        "BSE HC": "BSEHEALTHCARE",
        "INFRA": "BSEINDIAINFRASTRUCTUREINDEX",
        "INDSTR": "BSEINDUSTRIALS",
        "BSE IT": "BSEINFORMATIONTECHNOLOGY",
        "BSEIPO": "BSEIPO",
        "LRGCAP": "BSELARGECAP",
        "METAL": "BSEMETAL",
        "MIDCAP": "BSEMIDCAP",
        "MIDSEL": "BSEMIDCAPSELECTINDEX",
        "OILGAS": "BSEOIL&GAS",
        "POWER": "BSEPOWER",
        "BSEPSU": "BSEPSU",
        "REALTY": "BSEREALTY",
        "SMLCAP": "BSESMALLCAP",
        "SMLSEL": "BSESMALLCAPSELECTINDEX",
        "SMEIPO": "BSESMEIPO",
        "TECK": "BSETECK",
        "TELCOM": "BSETELECOM",
    })

    # GLOBAL_INDEX symbol normalisation (Upstox world indices & indicators).
    # Mapped to OpenAlgo standard symbols listed in docs/prompt/symbol-format.md.
    global_idx_mask = df["exchange"] == "GLOBAL_INDEX"
    df.loc[global_idx_mask, "symbol"] = df.loc[global_idx_mask, "symbol"].replace({
        # World indices
        "^HSI": "HANGSENG",
        "^DJI": "DOWJONES",
        "^FTSE": "UK100",
        "^GSPC": "US500",
        "^GDAXI": "GERMANY40",
        "^FCHI": "FRANCE40",
        "^N225": "JAPAN225",
        "IXIX": "US100",
        "GIFT NIFTY": "GIFTNIFTY",
        "DOW FUTURES": "US30",
        # Global indicators (commodities / FX reference rates)
        "BZUSD": "BRENTOIL",
        "CLUSD": "WTIOIL",
    })

    # Upstox ships tick_size in paise on every tradeable segment, so rupees is
    # that value over 100: NSE_EQ arrives as 1/5/10, NSE_FO and BSE_FO as 5,
    # MCX_FO as 50, BCD_FO and NCD_FO as 0.25. Left raw, BSE_FO SENSEX options
    # report a tick of Rs 5.00 instead of Rs 0.05, and anything rounding a price
    # to that tick lands 100x too coarse.
    #
    # Unlike Dhan, no index exception is needed here: Upstox sends null rather
    # than a rupee value for NSE_INDEX and BSE_INDEX, which coerces to NaN and
    # divides harmlessly.
    df["tick_size"] = pd.to_numeric(df["tick_size"], errors="coerce") / 100

    return df


def iter_upstox_dataframes(path, batch_size=2000):
    """Yield transformed instrument batches without loading the full JSON file."""
    import ijson

    logger.info("Processing Upstox Data in batches of %s", batch_size)
    batch = []
    with open(path, "rb") as source:
        for record in ijson.items(source, "item"):
            batch.append(record)
            if len(batch) >= batch_size:
                yield process_upstox_dataframe(pd.DataFrame.from_records(batch))
                batch.clear()
        if batch:
            yield process_upstox_dataframe(pd.DataFrame.from_records(batch))




def delete_upstox_temp_data(input_path, output_path):
    try:
        removed = []
        for path in (input_path, output_path):
            if os.path.exists(path):
                os.remove(path)
                removed.append(path)
        if removed:
            logger.info("Deleted Upstox temporary files: %s", ", ".join(removed))
    except Exception as e:
        logger.error(f"An error occurred while deleting the file: {e}")


def master_contract_download():
    logger.info("Downloading Master Contract")
    url = "https://assets.upstox.com/market-quote/instruments/exchange/complete.json.gz"
    input_path = "tmp/temp_upstox.json.gz"
    output_path = "tmp/upstox.json"
    try:
        os.makedirs("tmp", exist_ok=True)
        download_and_unzip_upstox_data(url, input_path, output_path)

        batches = iter_upstox_dataframes(output_path)
        # Some initial batches may contain only filtered NSE_COM rows. Skip
        # empty transformed batches and start with the first usable batch.
        usable_batches = (frame for frame in batches if not frame.empty)
        first_batch = next(usable_batches, None)
        if first_batch is None:
            raise ValueError("Upstox master contract contained no usable instrument records")

        # Replace the current master in one transaction. If any batch fails,
        # rollback restores the previous symbol table instead of leaving it empty.
        total = 0
        try:
            SymToken.query.delete(synchronize_session=False)
            rows = first_batch.to_dict(orient="records")
            if rows:
                db_session.bulk_insert_mappings(SymToken, rows)
                total += len(rows)
            del rows, first_batch
            for frame in usable_batches:
                rows = frame.to_dict(orient="records")
                if rows:
                    db_session.bulk_insert_mappings(SymToken, rows)
                    total += len(rows)
                del rows, frame
            if total == 0:
                raise ValueError("Upstox master contract produced zero database rows")
            db_session.commit()
        except Exception:
            db_session.rollback()
            raise

        logger.info("Upstox master contract replaced successfully: %s instruments", total)
        return socketio.emit(
            "master_contract_download",
            {"status": "success", "message": f"Successfully Downloaded {total} instruments"},
        )
    except Exception as e:
        db_session.rollback()
        logger.exception("Upstox master contract download failed")
        return socketio.emit("master_contract_download", {"status": "error", "message": str(e)})
    finally:
        delete_upstox_temp_data(input_path, output_path)


def search_symbols(symbol, exchange):
    return SymToken.query.filter(
        SymToken.symbol.like(f"%{symbol}%"), SymToken.exchange == exchange
    ).all()
