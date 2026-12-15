// the BlockRAM in the simulation netlist: a black box, memtest_sim.v has its model
(* blackbox *)
module fab_bram #(parameter K = 0) (
    input wire clk, input wire [7:0] rd_addr, output wire [31:0] rd_data, input wire [7:0] wr_addr,
    input wire [31:0] wr_data, input wire C0, input wire C1, input wire C2, input wire C3, input wire C4, input wire C5
);
endmodule
