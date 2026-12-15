// The SRAM macro of BlockRAM_1KB (as tb/sram_sim.v) with at most one storage fault:
// kind fk at word fa, bit fb; fo: another word, fn: another bit (fk 0: no fault).
module sram_1rw1r_32_256_8_sky130 #(
    parameter integer NUM_WMASKS = 4, parameter integer DATA_WIDTH = 32,
    parameter integer ADDR_WIDTH = 8, parameter integer RAM_DEPTH = 1 << ADDR_WIDTH, parameter integer DELAY = 3
) (
    input wire clk0, input wire csb0, input wire web0, input wire [NUM_WMASKS-1:0] wmask0,
    input wire [ADDR_WIDTH-1:0] addr0, input wire [DATA_WIDTH-1:0] din0, output wire [DATA_WIDTH-1:0] dout0,
    input wire clk1, input wire csb1, input wire [ADDR_WIDTH-1:0] addr1, output wire [DATA_WIDTH-1:0] dout1
);
    reg [DATA_WIDTH-1:0] mem [0:RAM_DEPTH-1];
    reg [ADDR_WIDTH-1:0] a1, a;
    reg [DATA_WIDTH-1:0] old, w;
    reg collide, rdist = 0;
    integer fk = 0, fb = 0, fn = 0, i;
    reg [ADDR_WIDTH-1:0] fa = 0, fo = 0;
    wire we = !csb0 && !web0;
    always @(posedge clk0) if (we) begin
        a = (fk == 5 && addr0 == fa) ? fo : addr0;
        old = mem[a];
        w = old;
        for (i = 0; i < 4; i = i + 1) if (wmask0[i]) w[8*i +: 8] = din0[8*i +: 8];
        if (a == fa) case (fk)
            1: w[fb] = 1'b0;                                                  // stuck at 0
            2: w[fb] = 1'b1;                                                  // stuck at 1
            3: if (old[fb] === 1'b0 && w[fb] === 1'b1) w[fb] = 1'b0;          // no 0 to 1
            4: if (old[fb] === 1'b1 && w[fb] === 1'b0) w[fb] = 1'b1;          // no 1 to 0
            6: if ((old[fb] ^ w[fb]) === 1'b1) mem[fo][fb] <= ~mem[fo][fb];   // a change flips a bit of another word
            7: begin w[fb] = w[fb] & w[fn]; w[fn] = w[fb]; end                // short inside the word
            default: ;
        endcase
        // a write disturbed by a read on the other port
        if (fk == 9 && addr0 == fa && !csb1 && addr1 != addr0) w[fb] = ~w[fb];
        mem[a] <= w;
    end
    always @(posedge clk1) begin
        a1 <= (fk == 5 && addr1 == fa) ? fo : addr1;                          // two addresses, one word
        collide <= we && (addr0 == addr1);
        rdist <= fk == 8 && addr1 == fa && we && addr0 != addr1;              // a read disturbed by a write
    end
    assign dout1 = collide ? {DATA_WIDTH{1'bx}} : mem[a1] ^ (rdist ? (32'd1 << fb) : 32'd0);
    assign dout0 = {DATA_WIDTH{1'bx}};
endmodule
