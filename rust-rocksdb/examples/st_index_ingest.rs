use rocksdb::{
    BlockBasedOptions, DBOptions, FlushOptions, ReadOptions, Writable, DB,
};

fn put_u32_be(dst: &mut Vec<u8>, value: u32) {
    dst.extend_from_slice(&value.to_be_bytes());
}

fn put_u64_be(dst: &mut Vec<u8>, value: u64) {
    dst.extend_from_slice(&value.to_be_bytes());
}

/*
E7 payload layout:
[0]      magic = 0xE7
[1..5]   bucket_id, big-endian
[5..13]  zorder, big-endian
[13..21] vehicle_id, big-endian
[21..25] segment_seq, big-endian
[25..27] chunk_seq, big-endian
*/
fn e7_key(
    bucket_id: u32,
    zorder: u64,
    vehicle_id: u64,
    segment_seq: u32,
    chunk_seq: u16,
) -> Vec<u8> {
    let mut key = Vec::with_capacity(27);
    key.push(0xE7);
    put_u32_be(&mut key, bucket_id);
    put_u64_be(&mut key, zorder);
    put_u64_be(&mut key, vehicle_id);
    put_u32_be(&mut key, segment_seq);
    key.extend_from_slice(&chunk_seq.to_be_bytes());
    key
}

/*
Seg2 value layout:
[0..4]    magic = "Seg2", native little-endian u32
[4..32]   t_start, t_end, x_min, y_min, x_max, y_max, point_count
[32..]    point records: unix_time(u32 LE), x(float LE), y(float LE)
*/
fn seg2_value(
    t_start: u32,
    t_end: u32,
    x_min: f32,
    y_min: f32,
    x_max: f32,
    y_max: f32,
    points: &[(u32, f32, f32)],
) -> Vec<u8> {
    let mut value = Vec::with_capacity(32 + points.len() * 12);
    value.extend_from_slice(&0x32676553u32.to_ne_bytes());
    value.extend_from_slice(&t_start.to_ne_bytes());
    value.extend_from_slice(&t_end.to_ne_bytes());
    value.extend_from_slice(&x_min.to_ne_bytes());
    value.extend_from_slice(&y_min.to_ne_bytes());
    value.extend_from_slice(&x_max.to_ne_bytes());
    value.extend_from_slice(&y_max.to_ne_bytes());
    value.extend_from_slice(&(points.len() as u32).to_ne_bytes());

    for &(timestamp, x, y) in points {
        value.extend_from_slice(&timestamp.to_ne_bytes());
        value.extend_from_slice(&x.to_ne_bytes());
        value.extend_from_slice(&y.to_ne_bytes());
    }
    value
}

fn main() {
    let db_path = "/home/lfh/stlsm_tikv/st_index_smoke/db";

    let mut db_options = DBOptions::new();
    db_options.create_if_missing(true);

    let mut table_options = BlockBasedOptions::new();
    table_options.set_block_size(256);
    table_options.set_experimental_spatio_temporal_meta(true);
    db_options.set_block_based_table_factory(&table_options);

    let db = DB::open(db_options, db_path).expect("open DB");

    for i in 0..200u32 {
        let timestamp = 1_600_000_000 + i;
        let x = 120.50 + (i as f32) * 0.0001;
        let y = 31.20 + (i as f32) * 0.0001;

        let key = e7_key(
            timestamp / 3600,
            i as u64,
            90000000000000 + i as u64,
            1,
            i as u16,
        );

        let value = seg2_value(
            timestamp,
            timestamp + 10,
            x,
            y,
            x,
            y,
            &[(timestamp, x, y)],
        );

        db.put(&key, &value).expect("put");
    }

    let mut flush_options = FlushOptions::default();
    flush_options.set_wait(true);
    db.flush(&flush_options).expect("flush");

    let mut read_options = ReadOptions::new();
    read_options.set_st_prune_scan(
        true,
        1_600_000_050,
        1_600_000_100,
        120.50,
        31.20,
        120.60,
        31.30,
        3600,
    );

    let value = db.get_opt(
        &e7_key(444444, 50, 90000000000050, 1, 50),
        &read_options,
    );

    println!("SMOKE_DB={}", db_path);
    println!("READ_RESULT={:?}", value.expect("get"));
    println!("ST_INDEX_SMOKE_WRITE_FLUSH_OK");
}
