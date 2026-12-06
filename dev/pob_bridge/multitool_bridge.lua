-- multitool_bridge.lua -- headless Path of Building 2 calculation worker for PoE2 MultiTool (Linux).
--
-- Usage (run by core/pob.py, never by hand in production):
--
--     cd <PathOfBuilding-PoE2>/src && luajit /abs/path/multitool_bridge.lua <job.json> <result.json>
--
-- The working directory MUST be the PoB2 "src" directory (HeadlessWrapper.lua, Launch.lua, Modules/,
-- Classes/, Data/ live there); runtime Lua libraries are taken from ../runtime/lua.
--
-- job.json (written by Python, private per-job directory):
--   {
--     "protocol": 1,
--     "xml_path": "/private/job/dir/build.xml",     -- PoB2 build XML (decoded build code)
--     "user_dir": "/private/job/dir/user",           -- PoB "user path" (Settings.xml etc. stay in here)
--     "swaps": [                                     -- optional item comparisons, each independent
--        {"id": "ring", "slot": "Ring 1", "item_text": "<game clipboard or PoB item text>"},
--        {"id": "unequip", "slot": "Ring 2", "item_text": null}     -- null = slot emptied
--     ],
--     "extra_stats": ["Str", "Dex"]                  -- optional extra mainOutput keys to report
--   }
--
-- result.json (single JSON object, written once at the end; stdout/stderr are diagnostics only):
--   {"protocol": 1, "ok": true, "engine": {...}, "build": {...}, "base": {stat: number},
--    "stat_meta": [{"stat", "label", "fmt", "lower_is_better"}], "swaps": [{"id", "ok", "stats", ...}],
--    "warnings": [...], "timing_ms": {...}}
--   or {"protocol": 1, "ok": false, "error": "...", "stage": "..."}
--
-- Nothing here touches the network: lcurl is stubbed by HeadlessWrapper and update checks never run.

local PROTOCOL = 1
local jobPath, resultPath = arg and arg[1], arg and arg[2]

local t0 = os.clock()
local function elapsedMs() return math.floor((os.clock() - t0) * 1000 + 0.5) end

-- ----------------------------------------------------------------------------------------------
-- minimal JSON (encoder + decoder) so that we do not depend on the runtime before it is loaded
-- ----------------------------------------------------------------------------------------------
local function jsonEscape(s)
	return (s:gsub('[%c"\\]', function(c)
		local map = { ['"'] = '\\"', ['\\'] = '\\\\', ['\n'] = '\\n', ['\r'] = '\\r', ['\t'] = '\\t' }
		return map[c] or string.format("\\u%04x", c:byte())
	end))
end

local encode
local function isArray(t)
	local n = 0
	for k in pairs(t) do
		if type(k) ~= "number" or k < 1 or math.floor(k) ~= k then return false end
		n = n + 1
	end
	return n == #t
end
encode = function(v, depth)
	depth = depth or 0
	if depth > 40 then return "null" end
	local tv = type(v)
	if v == nil then return "null"
	elseif tv == "boolean" then return v and "true" or "false"
	elseif tv == "number" then
		if v ~= v or v == math.huge or v == -math.huge then return "null" end
		if v == math.floor(v) and math.abs(v) < 1e15 then return string.format("%d", v) end
		return string.format("%.10g", v)
	elseif tv == "string" then return '"' .. jsonEscape(v) .. '"'
	elseif tv == "table" then
		local parts = {}
		if next(v) == nil then return (getmetatable(v) == "object") and "{}" or "[]" end
		if isArray(v) then
			for i = 1, #v do parts[#parts + 1] = encode(v[i], depth + 1) end
			return "[" .. table.concat(parts, ",") .. "]"
		end
		local keys = {}
		for k in pairs(v) do keys[#keys + 1] = tostring(k) end
		table.sort(keys)
		for _, k in ipairs(keys) do
			local val = v[k]
			if val == nil then val = v[tonumber(k)] end
			parts[#parts + 1] = '"' .. jsonEscape(k) .. '":' .. encode(val, depth + 1)
		end
		return "{" .. table.concat(parts, ",") .. "}"
	end
	return "null"
end

local function decodeJSON(str)
	local pos = 1
	local function ws() pos = str:find("[^ \t\r\n]", pos) or #str + 1 end
	local value
	local function parseString()
		local out, i = {}, pos + 1
		while true do
			local c = str:sub(i, i)
			if c == "" then error("unterminated string") end
			if c == '"' then pos = i + 1; break end
			if c == "\\" then
				local e = str:sub(i + 1, i + 1)
				local map = { b = "\b", f = "\f", n = "\n", r = "\r", t = "\t", ['"'] = '"', ["\\"] = "\\", ["/"] = "/" }
				if e == "u" then
					local cp = tonumber(str:sub(i + 2, i + 5), 16)
					i = i + 6
					if cp >= 0xD800 and cp <= 0xDBFF and str:sub(i, i + 1) == "\\u" then
						local lo = tonumber(str:sub(i + 2, i + 5), 16)
						cp = 0x10000 + (cp - 0xD800) * 0x400 + (lo - 0xDC00)
						i = i + 6
					end
					if cp < 0x80 then out[#out + 1] = string.char(cp)
					elseif cp < 0x800 then out[#out + 1] = string.char(0xC0 + math.floor(cp / 64), 0x80 + cp % 64)
					elseif cp < 0x10000 then out[#out + 1] = string.char(0xE0 + math.floor(cp / 4096), 0x80 + math.floor(cp / 64) % 64, 0x80 + cp % 64)
					else out[#out + 1] = string.char(0xF0 + math.floor(cp / 262144), 0x80 + math.floor(cp / 4096) % 64, 0x80 + math.floor(cp / 64) % 64, 0x80 + cp % 64) end
				else
					out[#out + 1] = map[e] or e
					i = i + 2
				end
			else
				local j = str:find('["\\]', i) or #str + 1
				out[#out + 1] = str:sub(i, j - 1)
				i = j
			end
		end
		return table.concat(out)
	end
	value = function()
		ws()
		local c = str:sub(pos, pos)
		if c == "{" then
			local t = {}
			pos = pos + 1; ws()
			if str:sub(pos, pos) == "}" then pos = pos + 1; return t end
			while true do
				ws(); local k = parseString(); ws()
				pos = pos + 1 -- ':'
				t[k] = value(); ws()
				local d = str:sub(pos, pos); pos = pos + 1
				if d == "}" then return t end
			end
		elseif c == "[" then
			local t = {}
			pos = pos + 1; ws()
			if str:sub(pos, pos) == "]" then pos = pos + 1; return t end
			while true do
				t[#t + 1] = value(); ws()
				local d = str:sub(pos, pos); pos = pos + 1
				if d == "]" then return t end
			end
		elseif c == '"' then return parseString()
		elseif str:sub(pos, pos + 3) == "true" then pos = pos + 4; return true
		elseif str:sub(pos, pos + 4) == "false" then pos = pos + 5; return false
		elseif str:sub(pos, pos + 3) == "null" then pos = pos + 4; return nil
		else
			local num = str:match("^-?%d+%.?%d*[eE]?[-+]?%d*", pos)
			if not num or num == "" then error("bad json at " .. pos) end
			pos = pos + #num
			return tonumber(num)
		end
	end
	return value()
end

local function readFile(path)
	local f, err = io.open(path, "rb")
	if not f then return nil, err end
	local data = f:read("*a")
	f:close()
	return data
end

local function writeResult(tbl)
	tbl.protocol = PROTOCOL
	tbl.timing_ms = tbl.timing_ms or {}
	tbl.timing_ms.total = elapsedMs()
	local text = encode(tbl)
	if not resultPath then io.stdout:write(text, "\n"); return end
	local tmp = resultPath .. ".tmp"
	local f = assert(io.open(tmp, "wb"))
	f:write(text)
	f:close()
	os.rename(tmp, resultPath)
end

local function fail(stage, msg)
	writeResult({ ok = false, stage = stage, error = tostring(msg) })
	os.exit(2)
end

-- `--check <result.json>`: compile every PoB2 Lua file with the syntax shims below and report the
-- ones stock LuaJIT still rejects (used by `python3 -m core.pob doctor`); no build is loaded.
local checkMode = jobPath == "--check"
if checkMode then resultPath = arg[2] end

if not checkMode and (not jobPath or not resultPath) then
	io.stderr:write("usage: luajit multitool_bridge.lua <job.json> <result.json> | --check [result.json]\n")
	os.exit(64)
end

local job, xmlText = {}, nil
if not checkMode then
	local jobText, jobErr = readFile(jobPath)
	if not jobText then fail("job", "cannot read job file: " .. tostring(jobErr)) end
	local okJob, parsed = pcall(decodeJSON, jobText)
	if not okJob or type(parsed) ~= "table" then fail("job", "invalid job JSON: " .. tostring(parsed)) end
	job = parsed
	if job.protocol ~= PROTOCOL then fail("job", "unsupported protocol " .. tostring(job.protocol)) end
	local xmlErr
	xmlText, xmlErr = readFile(job.xml_path or "")
	if not xmlText then fail("job", "cannot read build XML: " .. tostring(xmlErr)) end
end

if not io.open("HeadlessWrapper.lua", "rb") then
	fail("runtime", "working directory is not a PathOfBuilding-PoE2 src directory (HeadlessWrapper.lua missing)")
end

-- ----------------------------------------------------------------------------------------------
-- environment shims for running PoB2 outside its Windows SimpleGraphic host
-- ----------------------------------------------------------------------------------------------
package.path = "../runtime/lua/?.lua;../runtime/lua/?/init.lua;" .. package.path

-- lua-utf8 is a native module in the Windows runtime. PoB only uses a handful of functions on
-- short UI strings (number formatting, edit-control caret moves); this shim is UTF-8 aware where
-- it matters (reverse/next) and byte-based elsewhere, which is exact for the ASCII it receives.
package.preload["lua-utf8"] = function()
	local U = {}
	local charPattern = "[%z\1-\127\194-\244][\128-\191]*"
	U.charpattern = charPattern
	U.find, U.gsub, U.match, U.sub, U.len, U.lower, U.upper, U.gmatch, U.byte, U.char, U.format =
		string.find, string.gsub, string.match, string.sub, string.len, string.lower, string.upper,
		string.gmatch, string.byte, string.char, string.format
	function U.reverse(s)
		local chars = {}
		for ch in s:gmatch(charPattern) do table.insert(chars, 1, ch) end
		return table.concat(chars)
	end
	function U.next(s, i, step)
		i = i or 0
		step = step or 1
		if step >= 0 then
			local j = i + 1
			while j <= #s and s:byte(j) >= 128 and s:byte(j) < 192 do j = j + 1 end
			if j > #s then return nil end
			return j
		end
		local j = i - 1
		while j >= 1 and s:byte(j) >= 128 and s:byte(j) < 192 do j = j - 1 end
		if j < 1 then return nil end
		return j
	end
	return U
end

-- zlib through LuaJIT FFI (SimpleGraphic provides Inflate/Deflate on Windows; the headless
-- definitions return ""). Used by timeless-jewel lookup tables and build-code export.
local zlibInflate, zlibDeflate
do
	local okFfi, ffi = pcall(require, "ffi")
	local z
	if okFfi then
		for _, name in ipairs({ "libz.so.1", "z", "libz.so" }) do
			local ok, lib = pcall(ffi.load, name)
			if ok then z = lib; break end
		end
	end
	if z then
		ffi.cdef([[
			typedef struct z_stream_s {
				const unsigned char *next_in; unsigned int avail_in; unsigned long total_in;
				unsigned char *next_out; unsigned int avail_out; unsigned long total_out;
				const char *msg; void *state; void *zalloc; void *zfree; void *opaque;
				int data_type; unsigned long adler; unsigned long reserved;
			} z_stream;
			const char *zlibVersion(void);
			int inflateInit2_(z_stream *strm, int windowBits, const char *version, int stream_size);
			int inflate(z_stream *strm, int flush);
			int inflateEnd(z_stream *strm);
			int deflateInit2_(z_stream *strm, int level, int method, int windowBits, int memLevel, int strategy, const char *version, int stream_size);
			int deflate(z_stream *strm, int flush);
			int deflateEnd(z_stream *strm);
		]])
		local CHUNK = 65536
		local function run(isInflate, data, windowBits)
			local strm = ffi.new("z_stream")
			local rc
			if isInflate then
				rc = z.inflateInit2_(strm, windowBits, z.zlibVersion(), ffi.sizeof("z_stream"))
			else
				rc = z.deflateInit2_(strm, 9, 8, windowBits, 8, 0, z.zlibVersion(), ffi.sizeof("z_stream"))
			end
			if rc ~= 0 then return nil, "zlib init failed " .. rc end
			local input = ffi.new("unsigned char[?]", #data + 1)
			ffi.copy(input, data, #data)
			strm.next_in, strm.avail_in = input, #data
			local out, parts = ffi.new("unsigned char[?]", CHUNK), {}
			while true do
				strm.next_out, strm.avail_out = out, CHUNK
				rc = isInflate and z.inflate(strm, 0) or z.deflate(strm, 4) -- Z_NO_FLUSH / Z_FINISH
				local produced = CHUNK - strm.avail_out
				if produced > 0 then parts[#parts + 1] = ffi.string(out, produced) end
				if rc == 1 then break end -- Z_STREAM_END
				if rc ~= 0 and rc ~= -5 then -- Z_BUF_ERROR(-5) only means "call again"
					if isInflate then z.inflateEnd(strm) else z.deflateEnd(strm) end
					return nil, "zlib error " .. rc
				end
				if isInflate and strm.avail_in == 0 and produced == 0 then
					z.inflateEnd(strm)
					return nil, "truncated zlib stream"
				end
			end
			if isInflate then z.inflateEnd(strm) else z.deflateEnd(strm) end
			return table.concat(parts)
		end
		zlibInflate = function(data) return run(true, data, 15 + 32) end -- auto-detect zlib/gzip
		zlibDeflate = function(data, isGzip) return run(false, data, isGzip and 31 or 15) end
	end
end

-- PoB2's own LuaJIT build (SimpleGraphic) accepts compound assignment (`x += 1`, `s ..= t`);
-- stock LuaJIT 2.1 does not. When a chunk fails to compile we rewrite those statements to plain
-- assignments (`x = x + (rhs)`) and retry. A compound statement is recognised only where a
-- statement may start (line start, or after `do`/`then`/`else`/`end`/`;`/`)`), with an lvalue made
-- of names, fields and balanced brackets. The right-hand side runs, outside strings and brackets,
-- up to `;`, a comment, the keywords `end`/`else`/`elseif`/`until`, or the end of the line.
local function scanRhsEnd(line, i, stopAtComma)
	local depth, n = 0, #line
	while i <= n do
		local c = line:sub(i, i)
		if c == '"' or c == "'" then
			local j = i + 1
			while j <= n do
				local d = line:sub(j, j)
				if d == "\\" then j = j + 1 elseif d == c then break end
				j = j + 1
			end
			i = j + 1
		elseif c == "[" and line:sub(i, i + 1):match("^%[[=%[]") then
			local eq = line:match("^%[(=*)%[", i)
			if eq then
				local close = line:find("]" .. eq .. "]", i, true)
				i = close and close + #eq + 2 or n + 1
			else
				depth = depth + 1; i = i + 1
			end
		elseif c == "(" or c == "{" or c == "[" then depth = depth + 1; i = i + 1
		elseif c == ")" or c == "}" or c == "]" then
			if depth == 0 then return i - 1 end
			depth = depth - 1; i = i + 1
		elseif depth == 0 and (c == ";" or (stopAtComma and c == ",")) then return i - 1
		elseif depth == 0 and line:sub(i, i + 1) == "--" then return i - 1
		elseif depth == 0 and c:match("[%a_]") and not line:sub(i - 1, i - 1):match("[%w_]") then
			local word = line:match("^[%a_][%w_]*", i)
			if word == "end" or word == "else" or word == "elseif" or word == "until" then return i - 1 end
			i = i + #word
		else
			i = i + 1
		end
	end
	return n
end

local function lvalueStart(line, opPos)
	local j = opPos - 1
	while j >= 1 and line:sub(j, j):match("%s") do j = j - 1 end
	local stop = j
	local depth = 0
	while j >= 1 do
		local c = line:sub(j, j)
		if c == "]" then depth = depth + 1
		elseif c == "[" then if depth == 0 then return nil end; depth = depth - 1
		elseif depth == 0 and not c:match("[%w_%.:]") then break end
		j = j - 1
	end
	if depth ~= 0 or j == stop then return nil end
	local lhs = line:sub(j + 1, stop)
	if not lhs:match("^[%a_]") then return nil end
	return j + 1, lhs
end

local function rewriteCompound(src)
	local count = 0
	local out = {}
	for line in (src .. "\n"):gmatch("(.-)\n") do
		local searchFrom = 1
		while true do
			local s, e, opText = line:find("%s(%.%.)=[^=]", searchFrom)
			local s2, e2, op2 = line:find("%s([%+%-%*/%%%^])=[^=]", searchFrom)
			if s2 and (not s or s2 < s) then s, e, opText = s2, e2, op2 end
			if not s then break end
			local opPos = s + 1
			local lhsStart, lhs = lvalueStart(line, opPos)
			local before = lhsStart and line:sub(1, lhsStart - 1) or ""
			local okContext = lhsStart and (before:match("^%s*$") or before:match("[%s;%)]do%s+$") or before:match("^%s*do%s+$")
				or before:match("[%s%)]then%s+$") or before:match("[%s;]else%s+$") or before:match("^%s*else%s+$")
				or before:match("[%s;]end%s+$") or before:match(";%s*$") or before:match("%)%s+$"))
			if not okContext then
				searchFrom = e
			else
				local rhsStart = opPos + #opText + 1
				local rhsEnd = scanRhsEnd(line, rhsStart)
				local rhs = line:sub(rhsStart, rhsEnd):gsub("%s+$", "")
				local trailing = line:sub(rhsStart, rhsEnd):match("%s*$")
				local replacement = lhs .. " = " .. lhs .. " " .. opText .. " (" .. rhs:gsub("^%s+", "") .. ")"
				line = before .. replacement .. trailing .. line:sub(rhsEnd + 1)
				searchFrom = #before + #replacement + 1
				count = count + 1
			end
		end
		out[#out + 1] = line
	end
	return table.concat(out, "\n"), count
end

-- PoB2's LuaJIT also accepts safe navigation (`a.b?.c`, `t?.[k]`). Every use in PoB2 indexes a
-- plain name/field chain, so `chain?.x` becomes `(chain or EMPTY).x`, where EMPTY is a shared
-- read-only empty table: a nil chain yields nil instead of an error, as in PoB's interpreter.
MULTITOOL_EMPTY = setmetatable({}, { __newindex = function() error("MULTITOOL_EMPTY is read-only", 2) end })
local function rewriteSafeNav(src)
	local count = 0
	local out = {}
	for line in (src .. "\n"):gmatch("(.-)\n") do
		local code, comment = line, ""
		local cpos = line:find("%-%-")
		if cpos then code, comment = line:sub(1, cpos - 1), line:sub(cpos) end
		local n1, n2
		code, n1 = code:gsub("([%a_][%w_%.]*)%?%.%[", "(%1 or MULTITOOL_EMPTY)[")
		code, n2 = code:gsub("([%a_][%w_%.]*)%?%.([%a_])", "(%1 or MULTITOOL_EMPTY).%2")
		count = count + n1 + n2
		out[#out + 1] = code .. comment
	end
	return table.concat(out, "\n"), count
end

-- PoB2's LuaJIT accepts a bare `continue` statement inside loops. We turn each one into
-- `goto __mt_continue_N` and put the label `::__mt_continue_N::` right before the `end` (or
-- `until`) that closes the innermost enclosing loop; a label at the very end of a block is legal
-- even after locals were declared. A small tokenizer skips strings and comments and tracks blocks.
local function rewriteContinue(src)
	if not src:find("continue", 1, true) then return src, 0 end
	local i, n = 1, #src
	local stack, pendingLoop, edits, count, labelSeq = {}, 0, {}, 0, 0
	local prevWord
	local function prevSignificant(pos)
		local j = pos - 1
		while j >= 1 and src:sub(j, j):match("%s") do j = j - 1 end
		return j
	end
	while i <= n do
		local c = src:sub(i, i)
		if c == "-" and src:sub(i, i + 1) == "--" then
			local eq = src:match("^%-%-%[(=*)%[", i)
			if eq then
				local close = src:find("]" .. eq .. "]", i, true)
				i = close and close + #eq + 2 or n + 1
			else
				local nl = src:find("\n", i, true)
				i = nl and nl + 1 or n + 1
			end
			prevWord = nil
		elseif c == '"' or c == "'" then
			local j = i + 1
			while j <= n do
				local d = src:sub(j, j)
				if d == "\\" then j = j + 1 elseif d == c or d == "\n" then break end
				j = j + 1
			end
			i = j + 1
			prevWord = nil
		elseif c == "[" and src:match("^%[=*%[", i) then
			local eq = src:match("^%[(=*)%[", i)
			local close = src:find("]" .. eq .. "]", i, true)
			i = close and close + #eq + 2 or n + 1
			prevWord = nil
		elseif c:match("[%a_]") then
			local w = src:match("^[%a_][%w_]*", i)
			local pj = prevSignificant(i)
			local pc = pj >= 1 and src:sub(pj, pj) or ""
			local isField = (pc == "." and src:sub(pj - 1, pj) ~= "..") or (pc == ":" and src:sub(pj - 1, pj) ~= "::")
			if not isField then
				if w == "function" then
					stack[#stack + 1] = { kind = "block", isFunction = true }
				elseif w == "if" then
					stack[#stack + 1] = { kind = "block" }
				elseif w == "while" or w == "for" then
					pendingLoop = pendingLoop + 1
				elseif w == "do" then
					if pendingLoop > 0 then
						pendingLoop = pendingLoop - 1
						stack[#stack + 1] = { kind = "loop" }
					else
						stack[#stack + 1] = { kind = "block" }
					end
				elseif w == "repeat" then
					stack[#stack + 1] = { kind = "loop", isRepeat = true }
				elseif w == "end" or w == "until" then
					local top = table.remove(stack)
					if top and top.label then edits[#edits + 1] = { pos = i, len = 0, text = "::" .. top.label .. ":: " } end
				elseif w == "continue" and prevWord ~= "goto" and src:sub(pj - 1, pj) ~= "::" then
					local loop
					for k = #stack, 1, -1 do
						if stack[k].kind == "loop" then loop = stack[k]; break end
						if stack[k].kind == "block" and stack[k].isFunction then break end
					end
					if loop then
						if not loop.label then labelSeq = labelSeq + 1; loop.label = "__mt_continue_" .. labelSeq end
						edits[#edits + 1] = { pos = i, len = #w, text = "goto " .. loop.label }
						count = count + 1
					end
				end
			end
			prevWord = w
			i = i + #w
		elseif c:match("%d") then
			local num = src:match("^0[xX][%x%.]+[pP]?[%+%-]?%d*", i) or src:match("^%d[%d%.]*[eE]?[%+%-]?%d*", i)
			i = i + #num
			prevWord = nil
		else
			if not c:match("%s") then prevWord = nil end
			i = i + 1
		end
	end
	table.sort(edits, function(a, b) return a.pos > b.pos end)
	for _, e in ipairs(edits) do
		src = src:sub(1, e.pos - 1) .. e.text .. src:sub(e.pos + e.len)
	end
	return src, count
end

-- PoB2's LuaJIT accepts short lambdas `|a, b| -> expr`; rewrite them to
-- `function(a, b) return expr end`. The body ends at a top-level `,`, a closing bracket, `;`,
-- a comment, a block keyword or the end of the line.
local function rewriteLambda(src)
	local count = 0
	local out = {}
	for line in (src .. "\n"):gmatch("(.-)\n") do
		local from = 1
		while true do
			local s, e, params = line:find("|([%w_,%s]*)|%s*%->%s*", from)
			if not s then break end
			local bodyEnd = scanRhsEnd(line, e + 1, true)
			local body = line:sub(e + 1, bodyEnd):gsub("%s+$", "")
			local replacement = "function(" .. params .. ") return " .. body .. " end"
			line = line:sub(1, s - 1) .. replacement .. line:sub(bodyEnd + 1)
			from = s + #replacement
			count = count + 1
		end
		out[#out + 1] = line
	end
	return table.concat(out, "\n"), count
end

local realLoadfile = loadfile
local function compatLoadfile(path, ...)
	local fn, err = realLoadfile(path, ...)
	if fn or not path then return fn, err end
	local src = readFile(path)
	if not src then return fn, err end
	local fixed, n = rewriteCompound(src)
	local m
	fixed, m = rewriteSafeNav(fixed); n = n + m
	fixed, m = rewriteLambda(fixed); n = n + m
	fixed, m = rewriteContinue(fixed); n = n + m
	if n == 0 then return fn, err end
	local fn2, err2 = loadstring(fixed, "@" .. path)
	if fn2 then return fn2 end
	return nil, err .. " (compound-assignment rewrite also failed: " .. tostring(err2) .. ")"
end
loadfile = compatLoadfile

-- `require` goes through package.loaders, not loadfile: put a Lua-file searcher with the same
-- rewrites in front of the stock one.
table.insert(package.loaders, 2, function(name)
	local fileName = name:gsub("%.", "/")
	for template in package.path:gmatch("[^;]+") do
		local path = template:gsub("%?", fileName)
		local f = io.open(path, "rb")
		if f then
			f:close()
			local fn, err = compatLoadfile(path)
			if not fn then error("error loading module '" .. name .. "' from file '" .. path .. "': " .. tostring(err), 2) end
			return fn
		end
	end
	return nil
end)

if checkMode then
	local failures, total, rewritten = {}, 0, 0
	local listing = io.popen("find . ../runtime/lua -name '*.lua' 2>/dev/null")
	for path in listing:lines() do
		if path:match("lua53_ops%.lua$") then goto nextFile end -- Lua 5.3 only, never loaded by LuaJIT
		total = total + 1
		local fn = realLoadfile(path)
		if not fn then
			local fixedFn, err = compatLoadfile(path)
			if fixedFn then rewritten = rewritten + 1 else failures[#failures + 1] = { path = path, error = tostring(err) } end
		end
		::nextFile::
	end
	listing:close()
	writeResult({ ok = #failures == 0, files = total, rewritten = rewritten, failures = failures })
	os.exit(#failures == 0 and 0 or 3)
end

local userDir = job.user_dir
local realDofile = function(path, ...)
	local fn, err = compatLoadfile(path)
	if not fn then error(err, 2) end
	return fn(...)
end
local function installHostOverrides()
	if zlibInflate then
		Inflate = function(data) return (zlibInflate(data or "")) end
		Deflate = function(data, isGzip) return zlibDeflate(data or "", isGzip) end
	end
	GetTime = function() return math.floor(os.clock() * 1000) end
	if userDir then
		GetUserPath = function() return userDir end
		GetScriptPath = function() return "." end
		GetRuntimePath = function() return "../runtime" end
	end
	MakeDir = function(path) os.execute("mkdir -p '" .. tostring(path):gsub("'", "") .. "' 2>/dev/null"); return true end
	-- Never open other programs or URLs from a worker.
	OpenURL = function() end
	SpawnProcess = function() end
	Copy = function() end
	Paste = function() return nil end
end
dofile = function(path, ...)
	local r = { realDofile(path, ...) }
	if path == "_SimpleGraphic.def.lua" then installHostOverrides() end
	return unpack(r)
end

-- HeadlessWrapper ends with an io.read() when start-up fails; make that return immediately.
io.read = function() return nil end

local tLoad0 = elapsedMs()
local okLoad, loadErr = pcall(realDofile, "HeadlessWrapper.lua")
dofile = realDofile
if not okLoad then fail("runtime", loadErr) end
if not build then
	fail("runtime", (__mainObject__ and __mainObject__.promptMsg) or "PoB did not initialise (no build module)")
end
local tLoad1 = elapsedMs()

-- ----------------------------------------------------------------------------------------------
-- load the build
-- ----------------------------------------------------------------------------------------------
local okBuild, buildErr = pcall(loadBuildFromXML, xmlText, "MultiTool job")
if not okBuild then fail("load", buildErr) end
if __mainObject__.promptMsg then fail("load", __mainObject__.promptMsg) end
build = __mainObject__.main.modes["BUILD"]
if not build or not build.calcsTab or not build.calcsTab.mainOutput then
	fail("load", "PoB could not calculate this build")
end
local tCalc = elapsedMs()

local mainOutput = build.calcsTab.mainOutput
local warnings = {}

-- stats to report: the sidebar list (what PoB stores as PlayerStat), extra save stats, job extras
local statKeys, statMeta, seen = {}, {}, {}
local function addKey(stat, meta)
	if stat and not seen[stat] then
		seen[stat] = true
		statKeys[#statKeys + 1] = stat
		if meta then statMeta[#statMeta + 1] = meta end
	end
end
for _, sd in ipairs(build.displayStats or {}) do
	if sd.stat and not sd.childStat and sd.stat ~= "SkillDPS" then
		addKey(sd.stat, { stat = sd.stat, label = sd.label, fmt = sd.fmt, lower_is_better = sd.lowerIsBetter and true or false })
	end
end
for _, s in ipairs(build.extraSaveStats or {}) do addKey(s) end
for _, s in ipairs({ "Life", "EnergyShield", "Mana", "Spirit", "Armour", "Evasion", "Str", "Dex", "Int",
	"FireResist", "ColdResist", "LightningResist", "ChaosResist", "TotalDPS", "CombinedDPS", "FullDPS",
	"TotalEHP", "MovementSpeedMod", "EffectiveMovementSpeedMod", "ReqStr", "ReqDex", "ReqInt" }) do addKey(s) end
for _, s in ipairs(job.extra_stats or {}) do addKey(s) end

local function pickStats(output)
	local out = {}
	if type(output) ~= "table" then return out end
	for _, k in ipairs(statKeys) do
		local v = output[k]
		if type(v) == "number" and v == v and v ~= math.huge and v ~= -math.huge then out[k] = v end
	end
	return out
end

-- build metadata
local spec = build.spec
local function slotItemText(slotName)
	local slot = build.itemsTab.slots[slotName]
	if not slot then return nil end
	local item = build.itemsTab.items[slot.selItemId]
	return item and item.raw or nil
end

local equipped = {}
for slotName, slot in pairs(build.itemsTab.slots) do
	local item = build.itemsTab.items[slot.selItemId]
	if item and not slot.nodeId then
		equipped[slotName] = { name = item.name, base = item.baseName, rarity = item.rarity }
	end
end

local mainSkillName
do
	local env = build.calcsTab.mainEnv
	local ms = env and env.player and env.player.mainSkill
	mainSkillName = ms and ms.activeEffect and ms.activeEffect.grantedEffect and ms.activeEffect.grantedEffect.name
end

local calcFunc, calcBase = build.calcsTab:GetMiscCalculator()
local baseStats = pickStats(calcBase or mainOutput)

-- ----------------------------------------------------------------------------------------------
-- item swaps (Compare Item / Quick Upgrade)
-- ----------------------------------------------------------------------------------------------
local function requirementsOf(item)
	local r = item.requirements or {}
	return {
		level = r.level or 0,
		str = r.strMod or r.str or 0,
		dex = r.dexMod or r.dex or 0,
		int = r.intMod or r.int or 0,
	}
end

local swapsOut = {}
for index, swap in ipairs(job.swaps or {}) do
	local entry = { id = swap.id or tostring(index), slot = swap.slot }
	local ok, err = pcall(function()
		local slotName = swap.slot
		local newItem
		if swap.item_text and swap.item_text ~= "" then
			newItem = new("Item"):Item(swap.item_text)
			if not newItem.base then
				error("PoB could not recognise the item base (" .. tostring(newItem.baseName or newItem.name or "?") .. ")")
			end
			newItem:NormaliseQuality()
			newItem:BuildModList()
			slotName = slotName or newItem:GetPrimarySlot()
			if build.itemsTab.slots[slotName] and not build.itemsTab:IsItemValidForSlot(newItem, slotName) then
				error("item cannot be equipped in " .. slotName)
			end
			entry.item = { name = newItem.name, base = newItem.baseName, rarity = newItem.rarity, type = newItem.type }
			entry.requirements = requirementsOf(newItem)
		end
		if not slotName or not build.itemsTab.slots[slotName] then
			error("unknown slot " .. tostring(slotName))
		end
		entry.slot = slotName
		local old = build.itemsTab.items[build.itemsTab.slots[slotName].selItemId]
		entry.replaced = old and { name = old.name, base = old.baseName, rarity = old.rarity } or nil
		local output
		if newItem then
			output = calcFunc({ repSlotName = slotName, repItem = newItem }, true)
		else
			-- empty the slot: PoB compares "removing" by passing the slot with no item
			output = calcFunc({ repSlotName = slotName, repItem = nil }, true)
		end
		entry.stats = pickStats(output)
		if entry.requirements then
			local r = entry.requirements
			local level = build.characterLevel or 1
			entry.requirements_met = (r.level <= level)
				and (r.str <= (entry.stats.Str or 0))
				and (r.dex <= (entry.stats.Dex or 0))
				and (r.int <= (entry.stats.Int or 0))
		end
	end)
	entry.ok = ok
	if not ok then entry.error = tostring(err) end
	swapsOut[#swapsOut + 1] = entry
end

-- the misc calculator recomputes FullDPS only when asked (second argument above); keep the base
-- comparable by asking for it the same way
do
	local okFull, fullBase = pcall(calcFunc, {}, true)
	if okFull and type(fullBase) == "table" then baseStats = pickStats(fullBase) end
end

writeResult({
	ok = true,
	engine = {
		name = "PathOfBuilding-PoE2",
		version = launch and launch.versionNumber or "?",
		branch = launch and launch.versionBranch or nil,
		tree_version = spec and spec.treeVersion or nil,
		target_version = build.targetVersion,
		calc_mode = "headless",
	},
	build = {
		class = spec and spec.curClassName or nil,
		ascendancy = spec and spec.curAscendClassName or nil,
		level = build.characterLevel,
		main_skill = mainSkillName,
		main_socket_group = build.mainSocketGroup,
		weapon_set = build.itemsTab.activeItemSet and (build.itemsTab.activeItemSet.useSecondWeaponSet and 2 or 1) or 1,
		equipped = equipped,
	},
	base = baseStats,
	stat_meta = statMeta,
	swaps = swapsOut,
	warnings = warnings,
	timing_ms = { runtime_load = tLoad1 - tLoad0, build_load = tCalc - tLoad1 },
})
os.exit(0)
