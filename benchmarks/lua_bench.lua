-- Deterministic multi-subsystem Lua 5.4 benchmark exercising:
-- VM dispatch, closures, metamethods, recursive AST evaluator, table hashing,
-- sorting, string pattern matching, and coroutine scheduling.

local function lcg(seed)
  local s = seed
  return function()
    s = (s * 1103515245 + 12345) & 0x7fffffff
    return s
  end
end

-- 1. AST construction & recursive evaluation with metatables
local ExprMT = {}
ExprMT.__index = ExprMT
function ExprMT:eval(env)
  local k = self.kind
  if k == "lit" then return self.val
  elseif k == "var" then return env[self.name] or 0
  elseif k == "add" then return self.a:eval(env) + self.b:eval(env)
  elseif k == "sub" then return self.a:eval(env) - self.b:eval(env)
  elseif k == "mul" then return (self.a:eval(env) * self.b:eval(env)) & 0xffffffff
  elseif k == "xor" then return self.a:eval(env) ~ self.b:eval(env)
  elseif k == "cond" then
    if (self.c:eval(env) & 1) == 0 then return self.a:eval(env) else return self.b:eval(env) end
  end
  return 0
end

local function make_ast(rng, depth)
  if depth <= 0 then
    if (rng() & 1) == 0 then
      return setmetatable({kind = "lit", val = rng() % 997}, ExprMT)
    else
      return setmetatable({kind = "var", name = "v" .. (rng() % 8)}, ExprMT)
    end
  end
  local ops = {"add", "sub", "mul", "xor", "cond"}
  local op = ops[(rng() % #ops) + 1]
  if op == "cond" then
    return setmetatable({kind = op, c = make_ast(rng, depth - 1),
                         a = make_ast(rng, depth - 1), b = make_ast(rng, depth - 1)}, ExprMT)
  end
  return setmetatable({kind = op, a = make_ast(rng, depth - 1), b = make_ast(rng, depth - 1)}, ExprMT)
end

local rng = lcg(20261215)
local trees = {}
for i = 1, 64 do trees[i] = make_ast(rng, 5) end

local env = {v0=3, v1=7, v2=11, v3=17, v4=23, v5=29, v6=31, v7=37}
local acc = 0
for r = 1, 900 do
  env.v0 = (env.v0 + r) & 0xffff
  env.v3 = (env.v3 ~ (r * 13)) & 0xffff
  for i = 1, #trees do
    acc = (acc ~ (trees[i]:eval(env) + i * r)) & 0xffffffff
  end
end

-- 2. String pattern matching & table transformation
local words = {}
for i = 1, 8000 do
  local s = string.format("tok_%04d_val=%d_tag=%s", i, (rng() % 10000), (i % 2 == 0) and "alpha" or "beta")
  local id, val, tag = string.match(s, "tok_(%d+)_val=(%d+)_tag=(%a+)")
  local num = tonumber(id) * 31 + tonumber(val) + (#tag)
  words[i] = {k = num, s = tag .. id}
end
table.sort(words, function(a, b) return a.k < b.k end)
for i = 1, #words, 7 do
  acc = (acc ~ (words[i].k + #words[i].s)) & 0xffffffff
end

-- 3. Coroutine producer-consumer
local co = coroutine.create(function()
  local x = 13579
  for i = 1, 50000 do
    x = ((x * 1664525 + 1013904223) >> 3) & 0xffffffff
    coroutine.yield(x ~ i)
  end
end)
while true do
  local ok, v = coroutine.resume(co)
  if not ok or v == nil then break end
  acc = (acc ~ v) & 0xffffffff
end

print(string.format("lua_checksum=%08x", acc))
