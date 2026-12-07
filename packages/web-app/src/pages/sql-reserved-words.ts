// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/** The words each dialect the SQL builder writes reserves, so the builder quotes a table or column of that name in that
 *  dialect: SUM(o.select) does not parse, and FROM order o fails on Athena. Each list is the dialect's documented
 *  reserved words plus every name the server's own parser (sqlglot, which the save check and Tier 1 use) refuses bare
 *  in the builder's SQL, such as Trino's grant, fetch and tablesample or PostgreSQL's alter and drop;
 *  test_console_sql_builder_tier1.py fails when sqlglot refuses a name a list lacks. A name a dialect does not reserve
 *  stays bare there, so an older save over such a name still reads back as the builder's. */
const words = (text: string): ReadonlySet<string> =>
  new Set(text.trim().split(/\s+/));

export const RESERVED_WORDS: Readonly<Record<string, ReadonlySet<string>>> = {
  // PostgreSQL's reserved key words (the documentation's SQL Key Words appendix).
  POSTGRESQL: words(`
all alter analyse analyze and any array as asc asymmetric authorization between binary both case cast check
collate collation column concurrently constraint create cross current_catalog current_date current_role
current_schema current_time current_timestamp current_user default deferrable desc describe distinct do drop
else end except false fetch for foreign freeze from full glob grant group having ilike in initially inner
insert intersect into is isnull join lateral leading left like limit localtime localtimestamp natural not
notnull null offset on only or order out outer overlaps partitioned_by placing primary qualify references
regexp returning revoke right rlike rollback select session_user similar some symmetric system_user table
tablesample then to trailing true uncache union unique user using values variadic verbose when where window
with xor
`),
  // Trino's reserved keywords (its documentation's list, which Athena's DML shares).
  TRINO: words(`
alter and as between by case cast constraint create cross cube current_catalog current_date current_path
current_role current_schema current_time current_timestamp current_user deallocate delete describe distinct
drop else end escape except execute exists extract false fetch for from full glob grant group grouping
having ilike in inner insert intersect into is join json_array json_exists json_object json_query json_table
json_value lateral left like listagg localtime localtimestamp match_recognize natural normalize not notnull
null on or order out outer partitioned_by prepare recursive regexp returning revoke right rlike rollback
rollup select skip table tablesample then trim true uescape uncache union unnest using values when where
with xor
`),
  // Redshift's reserved words, as sqlglot 30.8 lists them.
  REDSHIFT: words(`
aes128 aes256 all allowoverwrite alter analyse analyze and any array as asc authorization az64 backup
between binary blanksasnull both bytedict bzip2 case cast check collate column constraint create credentials
cross current_date current_time current_timestamp current_user current_user_id default deferrable deflate
defrag delta delta32k desc describe disable distinct do drop else emptyasnull enable encode encrypt
encryption end except explicit false fetch for foreign freeze from full glob globaldict256 globaldict64k
grant group gzip having identity ignore ilike in initially inner insert intersect interval into is isnull
join lateral leading left like limit localtime localtimestamp lun luns lzo lzop minus mostly16 mostly32
mostly8 natural new not notnull null nulls off offline offset oid old on only open or order out outer
overlaps parallel partition partitioned_by percent permissions pivot placing primary qualify raw readratio
recover references regexp rejectlog resort respect restore returning revoke right rlike rollback select
session_user similar snapshot some sysdate system table tablesample tag tdes text255 text32k then timestamp
to top trailing true truncatecolumns type uncache union unique unnest unpivot user using variadic verbose
wallet when where with without xor
`),
  // Snowflake's reserved keywords (its documentation's list).
  SNOWFLAKE: words(`
account all alter and any as between by case cast check column connect connection constraint create cross
current current_date current_time current_timestamp current_user database delete describe distinct drop else
exists false fetch following for from full glob grant group gscluster having ilike in increment inner insert
intersect into is issue join lateral left like localtime localtimestamp match_recognize minus natural not
notnull null of on or order organization out outer partitioned_by qualify regexp returning revoke right
rlike rollback row rows sample schema select set some start table tablesample then to trigger true try_cast
uncache undrop union unique update using values view when whenever where window with xor
`),
  // Spark SQL's reserved keywords in ANSI mode.
  DATABRICKS: words(`
all alter and any array as at authorization between both by case cast check collate column commit constraint
create cross cube current current_date current_time current_timestamp current_user declare delete describe
distinct drop else end escape except exists external false fetch filter for foreign from full function glob
global grant group grouping having ilike in inner insert intersect interval into is join lateral leading
left like local match_recognize minus natural no not notnull null of on only or order out outer overlaps partition
partitioned_by position primary qualify range references regexp returning revoke right rlike rollback rollup
row rows select serdeproperties session_user set some start stream table tablesample then time to trailing
true truncate uncache union unique unknown update user using values when where window with xor
`),
  // MySQL's reserved words, as sqlglot 30.8 lists them.
  MYSQL: words(`
_armscii8 _ascii _big5 _binary _cp1250 _cp1251 _cp1256 _cp1257 _cp850 _cp852 _cp866 _cp932 _dec8 _eucjpms
_euckr _gb18030 _gb2312 _gbk _geostd8 _greek _hebrew _hp8 _keybcs2 _koi8r _koi8u _latin1 _latin2 _latin5
_latin7 _macce _macroman _sjis _swe7 _tis620 _ucs2 _ujis _utf16 _utf16le _utf32 _utf8 _utf8mb3 _utf8mb4
accessible add all alter analyze and as asc asensitive before between bigint binary blob both by call
cascade case change char character charset check collate column condition constraint continue convert create
cross cube cume_dist current_date current_time current_timestamp current_user cursor database databases
day_hour day_microsecond day_minute day_second dec decimal declare default delayed delete dense_rank desc
describe deterministic distinct distinctrow div double drop dual each else elseif empty enclosed escaped
except exists exit explain false fetch first_value float float4 float8 for force foreign from fulltext
function generated get glob grant group grouping groups having high_priority hour_microsecond hour_minute
hour_second if ignore ilike in index infile inner inout insensitive insert int int1 int2 int3 int4 int8
integer intersect interval into io_after_gtids io_before_gtids is iterate join json_table key keys kill lag
last_value lateral lead leading leave left like limit linear lines load localtime localtimestamp lock long
longblob longtext loop low_priority master_bind master_ssl_verify_server_cert match maxvalue mediumblob
mediumint mediumtext middleint minute_microsecond minute_second mod modifies natural no_write_to_binlog not
notnull nth_value ntile null numeric of on optimize optimizer_costs option optionally or order out outer
outfile over partition partitioned_by percent_rank precision primary procedure purge qualify range rank read
read_write reads real recursive references regexp release rename repeat replace require resignal restrict
return returning revoke right rlike rollback row row_number rows schema schemas second_microsecond select
sensitive separator set show signal smallint spatial specific sql sql_big_result sql_calc_found_rows
sql_small_result sqlexception sqlstate sqlwarning ssl starting stored straight_join system table tablesample
terminated then tinyblob tinyint tinytext to trailing trigger true uncache undo union unique unlock unsigned
update usage use using utc_date utc_time utc_timestamp values varbinary varchar varcharacter varying virtual
when where while window with write xor year_month zerofill
`),
};

/** Whether `dialect` reserves `name`; a dialect the builder doesn't know reserves any word one of the six does. */
export function isReserved(name: string, dialect: string): boolean {
  const own = RESERVED_WORDS[dialect];
  return own
    ? own.has(name)
    : Object.values(RESERVED_WORDS).some((set) => set.has(name));
}
