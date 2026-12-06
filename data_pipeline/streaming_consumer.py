"""
PySpark Structured Streaming Consumer for Real-Time Clinical Event Processing.
Reads real-time events from Redpanda / Kafka (`nicu.care.events`) and writes
micro-batches directly into the Medallion Bronze Parquet/Delta sink.
"""
import os
from pathlib import Path


def start_streaming_consumer(
    bootstrap_servers: str = os.getenv("KAFKA_BOOTSTRAP_SERVERS", "localhost:9092"),
    topic: str = os.getenv("KAFKA_EVENTS_TOPIC", "nicu.care.events"),
    output_dir: Path = Path(__file__).resolve().parent / "lakehouse" / "bronze" / "stream_events",
):
    from pyspark.sql import SparkSession
    from pyspark.sql import functions as F
    from pyspark.sql.types import DoubleType, StringType, StructField, StructType

    spark = (
        SparkSession.builder.appName("NICU-Structured-Streaming")
        .config("spark.jars.packages", "org.apache.spark:spark-sql-kafka-0-10_2.12:3.5.1")
        .getOrCreate()
    )

    event_schema = StructType([
        StructField("event_id", StringType(), True),
        StructField("event_type", StringType(), True),
        StructField("baby_id", StringType(), True),
        StructField("volume_ml", DoubleType(), True),
        StructField("timestamp", StringType(), True),
        StructField("metadata_json", StringType(), True),
    ])

    raw_stream = (
        spark.readStream.format("kafka")
        .option("kafka.bootstrap.servers", bootstrap_servers)
        .option("subscribe", topic)
        .option("startingOffsets", "latest")
        .load()
    )

    parsed_stream = (
        raw_stream.selectExpr("CAST(value AS STRING) as raw_json", "timestamp as kafka_ts")
        .select(F.from_json(F.col("raw_json"), event_schema).alias("data"), "kafka_ts")
        .select("data.*", "kafka_ts")
        .withColumn("_ingested_at", F.current_timestamp())
    )

    checkpoint_dir = output_dir.parent / "_checkpoints" / "stream_events"
    query = (
        parsed_stream.writeStream.format("parquet")
        .option("path", str(output_dir))
        .option("checkpointLocation", str(checkpoint_dir))
        .outputMode("append")
        .start()
    )
    query.awaitTermination()
